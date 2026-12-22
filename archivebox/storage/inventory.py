import hashlib
import logging
import os
from collections import defaultdict
from itertools import batched

from abx_dl.output_files import guess_mimetype
from django.db import connections, transaction
from django.db.models import F
from django.utils.encoding import repercent_broken_unicode

from archivebox.config.constants import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.misc.db import sqlite_immediate_transaction_mode
from archivebox.plugins.discovery import get_snapshot_file_inventory
from archivebox.uuid_compat import uuid7

from .backends import valid_name

logger = logging.getLogger(__name__)


def storage_name(name):
    """Keep native bytes local and expose a UTF-8 name to the catalog and bucket."""
    if name.isascii():
        return name
    try:
        name.encode()
        return name
    except UnicodeEncodeError:
        # Older wget versions/configurations shorten filenames by bytes.
        # Escape only affected components. Preserve real percent signs there
        # so two different byte sequences never collapse onto the same key.
        parts = name.split("/")
        for index, part in enumerate(parts):
            try:
                part.encode()
            except UnicodeEncodeError:
                raw = os.fsencode(part)
                escaped = repercent_broken_unicode(raw.replace(b"%", b"%25"))
                # A peer must be able to restore the file even if escaping
                # pushed one component past the filesystem's byte limit.
                parts[index] = escaped.decode() if len(escaped) <= 255 else hashlib.sha256(raw).hexdigest()
        return "/".join(parts)


def manifest_files(results):
    """Resolve DB manifests even when there is no local directory or File catalog."""
    files = {}
    for result_id, plugin, raw in results:
        # Current manifests already have the mapping shape. Re-validating millions
        # of entries with pydantic is only necessary for older encodings.
        manifest = raw if isinstance(raw, dict) else ArchiveResult._normalize_output_files(raw)
        for key, info in manifest.items():
            if not isinstance(info, dict):
                info = manifest[key] = {}
            name = ArchiveResult._resolve_output_file_path(plugin, key, manifest)
            if name and valid_name(name) and not info.get("is_dir") and info.get("mimetype") != "inode/directory":
                files.setdefault(name, (result_id, info))

    return files


def snapshot_files(snapshot, results, *, registered=(), missing_indexes=None):
    """Yield archive-relative metadata without opening or statting each output."""
    root = snapshot.output_dir
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    if not valid_name(prefix) or not root.resolve().is_relative_to(CONSTANTS.ARCHIVE_DIR.resolve()):
        raise ValueError(f"Invalid snapshot directory for {snapshot.pk}")

    files = manifest_files(results)
    has_outputs = bool(files)
    index = CONSTANTS.JSONL_INDEX_FILENAME
    # Only the snapshot owns its root manifest. A hook's inventory can
    # describe a previous version and must never give it a result owner.
    files.pop(index, None)
    index_size = None
    legacy_index = False
    # This may be a remote mount. Only read the inventory if its directory
    # exists, and never descend into plugin trees to fill historical gaps.
    try:
        entries = os.scandir(root)
    except FileNotFoundError:
        entries = None
    if entries is not None:
        with entries:
            for entry in entries:
                if entry.name == "hashes" and entry.is_dir(follow_symlinks=False):
                    if (root / "hashes/hashes.json").is_symlink():
                        continue
                    try:
                        inventory = get_snapshot_file_inventory(root)
                    except ValueError as error:
                        logger.warning("Invalid inventory for snapshot %s: %s", snapshot.pk, error)
                        continue
                    for name, info in (inventory or {}).items():
                        if name == index or not valid_name(name) or info.get("is_dir"):
                            continue
                        _, metadata = files.setdefault(name, (None, info))
                        if not metadata.get("size"):
                            metadata["size"] = info.get("size")
                elif entry.name not in files and valid_name(entry.name) and entry.is_file(follow_symlinks=False):
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                        if entry.name == index:
                            index_size = size
                        else:
                            if entry.name == CONSTANTS.JSON_INDEX_FILENAME and size:
                                legacy_index = True
                            files[entry.name] = (None, {"size": size})
                    except FileNotFoundError:
                        continue  # Retention can remove an output during the scan.

    # Publish the local root first so even an interrupted multi-batch registration
    # cannot leave a downloaded capture with only plugin rows.
    key = f"{prefix}/{index}"
    if index_size:
        yield {"path": key, "snapshot_id": snapshot.pk, "archiveresult_id": None, "size": index_size, "mimetype": guess_mimetype(index)}
    elif missing_indexes is not None and not legacy_index and (snapshot.downloaded_at or registered or has_outputs):
        # On a cold peer a complete catalog is already authoritative. Replaying
        # historical hook manifests here can resurrect deleted files or invent
        # a compact path for an object stored under a dashed UUID.
        if not any(
            (path / index).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() in registered for path in snapshot.storage_path_candidates()
        ):
            missing_indexes.append(snapshot.pk)
        return
    elif key not in registered and snapshot.downloaded_at and not (legacy_index and snapshot.fs_migration_needed):
        # The uploader must stop before sending any objects for this snapshot.
        raise FileNotFoundError(f"Snapshot {snapshot.pk} has no registered or local {index}")

    for name, (owner, info) in files.items():
        yield {
            "path": f"{prefix}/{storage_name(name)}",
            "snapshot_id": snapshot.pk,
            "archiveresult_id": owner,
            "size": ArchiveResult._coerce_output_file_size(info.get("size")),
            "mimetype": info.get("mimetype") or guess_mimetype(name),
        }


def register_snapshots(snapshots, result_model, file_model, using, *, known=None, missing_indexes=None):
    """Register a page and return the snapshot IDs already in the catalog."""
    ids = [snapshot.pk for snapshot in snapshots]
    results = defaultdict(list)
    rows = result_model.objects.using(using).filter(snapshot_id__in=ids).order_by(F("end_ts").desc(nulls_last=True), "-pk")
    catalog = file_model.objects.using(using).filter(snapshot_id__in=ids)
    existing = defaultdict(set)
    if known is not None and (len(ids) != 1 or known):
        raise ValueError("Expected one snapshot and an empty upload catalog")

    def read_catalog():
        return ((name, (size, mime)) for name, size, mime in catalog.values_list("path", "size", "mimetype"))

    if len(ids) == 1:
        # An upload consumes both projections in full. Avoid PostgreSQL's
        # DECLARE/FETCH/CLOSE round trips and sending the same UUID per file.
        pk = ids[0]
        results[pk] = list(rows.values_list("pk", "plugin", "output_files"))
        # Uploads need sizes and MIME types to update metadata after successful
        # PUTs. Reuse this projection when a preview or previous attempt already
        # registered the whole snapshot, including on repeated conflicts.
        if known is None:
            paths = set(catalog.values_list("path", flat=True))
        else:
            known.update(read_catalog())
            paths = known.keys()
        if paths:
            existing[pk] = paths
    else:
        # Stream backfill pages so the ORM does not cache a second copy.
        for snapshot_id, result_id, plugin, raw in rows.values_list("snapshot_id", "pk", "plugin", "output_files").iterator():
            results[snapshot_id].append((result_id, plugin, raw))
        for snapshot_id, name in catalog.values_list("snapshot_id", "path").iterator():
            existing[snapshot_id].add(name)

    # The upload worker needs the state before publishing rows, including
    # registrations by a different machine. Reuse this batch lookup.
    registered = set(existing)

    def missing():
        for snapshot in snapshots:
            paths = existing[snapshot.pk]
            for fields in snapshot_files(snapshot, results.pop(snapshot.pk, ()), registered=paths, missing_indexes=missing_indexes):
                if fields["path"] not in paths:
                    yield fields

    # Keep archive I/O outside transactions, even on a cold remote mount.
    seen = set()
    for batch in batched(missing(), 1000):
        # Later batches see our own inserts. Only the first locked observation
        # of each snapshot can classify it as an existing remote prefix.
        registered.update(register_files(batch, file_model, using) - seen)
        seen.update(item["snapshot_id"] for item in batch)
    if seen and known is not None:
        # The locked insert can find a concurrent backfill or a deleted owner.
        # Only the database can say which rows actually survived that race.
        known.clear()
        known.update(read_catalog())
    return registered


def register_files(batch, file_model, using):
    """Serialize manifest and late-file inserts under the same snapshot lock."""
    if not batch:
        return set()
    ids = {item["snapshot_id"] for item in batch}
    manager = file_model.objects.using(using)
    with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
        live = set(Snapshot.objects.using(using).select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
        # The scan deliberately runs outside the transaction. Retention can
        # remove one snapshot without invalidating the rest of the page.
        if live != ids:
            batch = [item for item in batch if item["snapshot_id"] in live]
            if not batch:
                return set()
        rows = manager.filter(snapshot_id__in=live)
        # A concurrent rescan may have found different keys in this prefix.
        registered = set(rows.order_by().values_list("snapshot_id", flat=True).distinct())
        paths = {item["path"] for item in batch}
        present = set(rows.filter(path__in=paths).values_list("snapshot_id", "path")) if registered else set()
        fresh = [item for item in batch if (item["snapshot_id"], item["path"]) not in present]
        # A plugin result can disappear independently of its snapshot.
        # Check only owners of new rows in one query for the whole batch.
        owners = {item["archiveresult_id"] for item in fresh if item["archiveresult_id"] is not None}
        if owners:
            live_owners = set(
                ArchiveResult.objects.using(using).select_for_update().filter(pk__in=owners).order_by("pk").values_list("pk", flat=True),
            )
            if live_owners != owners:
                fresh = [item for item in fresh if item["archiveresult_id"] is None or item["archiveresult_id"] in live_owners]
        if fresh:
            insert_files(manager, file_model, using, fresh)
    return registered


def insert_files(manager, file_model, using, batch):
    connection = connections[using]
    if connection.vendor != "sqlite":
        manager.bulk_create([file_model(**fields) for fields in batch])
        return
    # Collections with millions of outputs spend most of an SQLite import
    # constructing FieldFile descriptors. These are already stored names,
    # so bind the same values directly without allocating model instances.
    rows = [
        (
            uuid7().hex,
            item["path"],
            item["mimetype"],
            item["size"],
            item["snapshot_id"].hex,
            item["archiveresult_id"].hex if item["archiveresult_id"] else None,
        )
        for item in batch
    ]
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO storage_file (id, path, mimetype, size, snapshot_id, archiveresult_id) VALUES (%s,%s,%s,%s,%s,%s)",
            rows,
        )
