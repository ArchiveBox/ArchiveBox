"""Catalog reconciliation and explicit storage operations for archivebox update."""

import logging
from concurrent.futures import ThreadPoolExecutor
from itertools import batched

import click
from abx_dl.output_files import guess_mimetype
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import sqlite_immediate_transaction_mode

from .backends import DOWNLOAD_WORKERS, archive_storage, valid_name
from .inventory import insert_files, manifest_files
from .models import File

logger = logging.getLogger(__name__)


def remote_files(remote, prefix, *, links=None):
    if hasattr(remote, "iter_objects"):
        for name, obj in remote.iter_objects(prefix):
            # A link's object size measures the target string, not the output.
            # Keep the manifest's size for links instead of exposing link bodies.
            if name.endswith(remote.link_suffix):
                target = name.removesuffix(remote.link_suffix)
                if links is not None and valid_name(target):
                    links.add(target)
            elif valid_name(name):
                yield name, obj["Size"]
        return

    directories = [prefix]
    while directories:
        directory = directories.pop()
        try:
            children, names = remote.listdir(directory)
        except FileNotFoundError:
            continue
        directories.extend(directory + child + "/" for child in children if valid_name(child))
        for child in names:
            if valid_name(child):
                yield directory + child, remote.size(directory + child)


def snapshot_inventory(snapshot, storage, *, require_index=False):
    # A cold node cannot choose a legacy spelling from its local disk.
    # Keep the layouts separate, even when one contains a partial upload.
    roots = snapshot.storage_path_candidates()
    if not require_index:
        roots = (snapshot.output_dir, *roots)
    for root in dict.fromkeys(roots):
        prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
        if not valid_name(prefix[:-1]):
            raise ValueError(prefix)
        links = set()
        sizes = dict(remote_files(storage.remote, prefix, links=links))
        if require_index:
            if sizes.get(prefix + CONSTANTS.JSONL_INDEX_FILENAME):
                return prefix, sizes, links
        elif sizes or links:
            return prefix, sizes, links
    if not require_index:
        return roots[0].relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/", {}, set()
    return None


def rescan_snapshot(snapshot, storage, *, restore=False, inventory=None):
    from .workers import active_upload, settled

    repair = inventory is not None
    listing = inventory or snapshot_inventory(snapshot, storage)
    assert listing is not None
    prefix, sizes, links = listing
    # Finish reading before writing. Django wraps even a batched bulk_update
    # in a single transaction, so commit each group independently.
    rows = File.objects.filter(snapshot=snapshot)
    seen = set()
    changes = []
    for pk, name, previous in rows.values_list("pk", "path", "size").iterator():
        if name in sizes:
            seen.add(name)
            if not repair and sizes[name] != previous:
                changes.append((pk, name, sizes[name]))
    changes.extend((None, name, size) for name, size in sizes.items() if name not in seen)
    owners = {}
    if repair:
        # Only attach owners to objects actually present. A crash before the
        # last batch leaves the missing root discoverable on the next pass.
        index = prefix + CONSTANTS.JSONL_INDEX_FILENAME
        changes.sort(key=lambda change: change[1] == index)
        plugins = {name[len(prefix) :].split("/", 1)[0] for _, name, _ in changes if "/" in name[len(prefix) :]}
        if plugins:
            results = snapshot.archiveresult_set.filter(plugin__in=plugins).order_by(F("end_ts").desc(nulls_last=True), "-pk")
            owners = manifest_files(results.values_list("pk", "plugin", "output_files"))
            owners.pop(CONSTANTS.JSONL_INDEX_FILENAME, None)

    using = rows.db
    connection = connections[using]
    # A restore still needs the busy check when the catalog already matches.
    for batch in batched(changes, 500) if changes else [()]:
        updates = [(size, pk) for pk, name, size in batch if pk is not None]
        missing = {
            name: dict(
                snapshot_id=snapshot.pk,
                archiveresult_id=owners.get(name[len(prefix) :], (None,))[0],
                path=name,
                size=size,
                mimetype=guess_mimetype(name),
            )
            for pk, name, size in batch
            if pk is None
        }
        with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
            live = settled(type(snapshot)).filter(pk=snapshot.pk)
            if repair:
                live = live.filter(modified_at=snapshot.modified_at, fs_version=snapshot.fs_version, crawl_id=snapshot.crawl_id)
            if not live.select_for_update().exists() or active_upload(f"core.snapshot:{snapshot.pk}"):
                raise OSError(f"Snapshot {snapshot.pk} is busy")
            if missing:
                # A backfill may have registered these names during the listing.
                for name in rows.filter(path__in=list(missing)).values_list("path", flat=True):
                    missing.pop(name, None)
                if missing:
                    insert_files(rows, File, using, list(missing.values()))
            if updates and connection.vendor == "sqlite":
                # As in insert_files, bind scalar values directly. Building
                # hundreds of CASE expressions can starve other SQLite writers.
                with connection.cursor() as cursor:
                    cursor.executemany(
                        "UPDATE storage_file SET size = %s WHERE id = %s AND snapshot_id = %s",
                        [(size, pk.hex, snapshot.pk.hex) for size, pk in updates],
                    )
            elif updates:
                rows.bulk_update([File(pk=pk, size=size) for size, pk in updates], ["size"])
    if restore:
        # Catalog rows may outlive temporary files removed before upload.
        # Restore the listed objects and recorded links from this exact
        # inventory. A failed read of any of them must still fail the command.
        for name in sizes:
            storage.restore(name, recorded=False)
        if links:
            for name, _ in storage.children(prefix):
                key = prefix + name
                if key in links and key not in sizes:
                    storage.restore(key, recorded=False)
    return prefix.rstrip("/")


def pending_deletions():
    from django.core import signing
    from archivebox.machine.models import Process
    from .cleanup import destination

    # Result deletion removes the File rows before the remote objects. Don't
    # import those objects again while the signed cleanup job is outstanding.
    jobs = Process.objects.filter(process_type="worker", worker_type="storage-delete", status="queued")
    target = destination()
    pending = set()
    for cmd in jobs.values_list("cmd", flat=True).iterator():
        owner, model, pk, _, _ = signing.loads(cmd[0], salt="storage-delete")
        if owner == target and model == "core.snapshot":
            pending.add(pk)
    return pending


def missing_indexes():
    from random import randrange
    from django.db.models import Q, Subquery
    from archivebox.core.models import Snapshot
    from .workers import sealed_without_lease, with_snapshot_paths

    # Start peers at different points, then wrap. No node owns a permanent
    # partition, so offline nodes never strand work. Concurrent discoveries
    # converge under the same short snapshot locks as an explicit rescan.
    rows = with_snapshot_paths(sealed_without_lease(Snapshot)).order_by("pk")
    files = File.objects.filter(snapshot_id=OuterRef("pk"))
    # New uploads register the root first. Let the FK lookup stop there
    # instead of checking every key of every healthy capture on every node.
    indexes = files.filter(path__endswith="/" + CONSTANTS.JSONL_INDEX_FILENAME)
    rows = rows.annotate(has_files=Q(output_size__gt=0) | Exists(files), manifest=Subquery(indexes.values("path")[:1]))
    offset = randrange(rows.count() or 1)
    start = rows.values_list("pk", flat=True)[offset : offset + 1].first()
    if start is None:
        return
    for selection in (rows.filter(pk__gte=start), rows.filter(pk__lt=start)):
        for page in batched(selection.paged_iterator(chunk_size=256), 256):
            candidates = {}
            ambiguous = []
            for snapshot in page:
                if snapshot.has_retry_plugins or not (snapshot.downloaded_at or snapshot.has_files):
                    continue
                if snapshot.manifest:
                    if (CONSTANTS.ARCHIVE_DIR / snapshot.manifest).parent in snapshot.storage_path_candidates():
                        continue
                    # A plugin may have registered its own
                    # index.jsonl before the snapshot root.
                    ambiguous.append(snapshot.pk)
                candidates[snapshot.pk] = snapshot
            roots = File.objects.filter(snapshot_id__in=ambiguous, path__endswith="/" + CONSTANTS.JSONL_INDEX_FILENAME)
            for pk, name in roots.values_list("snapshot_id", "path"):
                if pk in candidates and (CONSTANTS.ARCHIVE_DIR / name).parent in candidates[pk].storage_path_candidates():
                    del candidates[pk]
            if candidates:
                pending = pending_deletions()
                yield from (s for s in candidates.values() if str(s.pk) not in pending)


def reconcile_catalog(storage):
    # Only LISTs run concurrently. Bound the number of inventories in memory
    # and keep database writes on a single connection.
    repaired = missing = 0
    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        for batch in batched(missing_indexes(), DOWNLOAD_WORKERS):
            pending = {s: pool.submit(snapshot_inventory, s, storage, require_index=True) for s in batch}
            for snapshot, future in pending.items():
                try:
                    listing = future.result()
                    if listing is None:
                        missing += 1
                        continue
                    rescan_snapshot(snapshot, storage, inventory=listing)
                    repaired += 1
                    if repaired % 100 == 0:
                        logger.info("Storage catalog reconciled %d snapshots", repaired)
                except Exception:
                    logger.exception("Unable to reconcile snapshot %s", snapshot.pk)
    logger.info("Storage catalog reconciled %d snapshots, %d missing index.jsonl", repaired, missing)


def update_storage(snapshots, action, *, batch_size):
    from archivebox.core.collection_dedupe import deduplicate_sealed
    from .workers import settled, upload_capture, with_snapshot_paths

    selected = snapshots.filter(pk__in=settled(snapshots.model).values("pk"))
    if action == "backfill":
        from archivebox.core.models import ArchiveResult
        from .inventory import register_snapshots

        # Fetch only the fields needed to resolve historical directory layouts.
        # A single crawl's URL list can otherwise dwarf the entire page.
        selected = with_snapshot_paths(selected.prefetch_related(None))
        storage = archive_storage()
        batch_size = min(64, max(1, batch_size))
        completed = failed = 0
        for page in batched(selected.paged_iterator(chunk_size=batch_size), batch_size):
            missing = []
            register_snapshots(page, ArchiveResult, File, selected.db, missing_indexes=missing)
            deleting = pending_deletions() if missing and storage.remote else set()
            for snapshot in page:
                if snapshot.pk in missing:
                    try:
                        if str(snapshot.pk) in deleting:
                            raise OSError("Pending storage deletion")
                        listing = snapshot_inventory(snapshot, storage, require_index=True) if storage.remote else None
                        if listing is None:
                            raise FileNotFoundError("Missing index.jsonl")
                        rescan_snapshot(snapshot, storage, inventory=listing)
                    except Exception as error:
                        click.echo(f"Snapshot {snapshot.pk}: {error}", err=True)
                        failed += 1
                        continue
                completed += 1
            click.echo(f"Registered {completed} snapshots through {page[-1].timestamp}")
        if failed:
            raise click.ClickException(
                f"Storage backfill failed for {failed} snapshots. Check index.jsonl on the capture node or in remote storage.",
            )
        click.echo(f"Storage backfill completed for {completed} snapshots")
        return

    storage = archive_storage()
    if storage.remote is None:
        raise click.ClickException("Configure remote storage in /admin/storage/setup/ before running --storage.")
    completed = failed = 0
    for snapshot in selected.paged_iterator(chunk_size=batch_size):
        try:
            if action == "upload":
                upload_capture(snapshot, storage)
            else:
                prefix = rescan_snapshot(snapshot, storage, restore=action == "restore")
                if action in ("dedupe", "migrate"):
                    for name, _ in storage.children(prefix):
                        storage.restore(f"{prefix}/{name}", recorded=False)
                    if action == "migrate":
                        if snapshot.fs_migration_needed:
                            source = CONSTANTS.ARCHIVE_DIR / prefix
                            if not source.is_dir():
                                raise FileNotFoundError(source)
                            snapshot.migrate_filesystem_to_current_version(source_dir=source)
                        # A failed upload leaves a complete local tree. Repeating
                        # this command must publish it even after fs_version advanced.
                        upload_capture(snapshot, storage)
                    if action == "dedupe" and deduplicate_sealed(snapshot.pk).get("errors"):
                        raise OSError("File deduplication failed")
            completed += 1
        except Exception:
            logger.exception("Storage %s failed for %s", action, snapshot.pk)
            failed += 1
    click.echo(f"Storage {action} completed for {completed} snapshots")
    if failed:
        raise click.ClickException(f"Storage {action} failed for {failed} snapshots")
