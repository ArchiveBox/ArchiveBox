"""Catalog reconciliation and explicit storage operations for archivebox update."""

import logging
from itertools import batched

import click
from abx_dl.output_files import guess_mimetype
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import sqlite_immediate_transaction_mode

from .backends import archive_storage, valid_name
from .inventory import insert_files, manifest_files, snapshot_roots
from .models import File

logger = logging.getLogger(__name__)


def remote_files(remote, prefix, *, links=None, listed=None):
    if listed is not None or hasattr(remote, "iter_objects"):
        objects = listed.items() if listed is not None else remote.iter_objects(prefix)
        for name, obj in objects:
            # A link's object size measures the target string, not the output.
            # Keep the manifest's size for links instead of exposing link bodies.
            if hasattr(remote, "link_suffix") and name.endswith(remote.link_suffix):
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


def snapshot_inventory(snapshot, storage):
    # A remote rescan may never register a timestamp or dashed path, even
    # temporarily. Migration lists the physical source without using File.
    if snapshot.fs_migration_needed:
        raise ValueError(f"Snapshot {snapshot.pk} requires storage migration")
    prefix = snapshot_roots(snapshot)[0].relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    remote = storage.remote
    if hasattr(remote, "snapshot_root") and remote.snapshot_root(prefix[:-1]) != prefix[:-1]:
        raise ValueError(f"Snapshot {snapshot.pk} requires storage migration")
    links = set()
    sizes = dict(remote_files(remote, prefix, links=links))
    if snapshot.downloaded_at and not sizes.get(prefix + CONSTANTS.JSONL_INDEX_FILENAME):
        raise FileNotFoundError(f"Missing index.jsonl for {snapshot.pk}")
    return prefix, sizes, links


def reconcile_snapshot(snapshot, storage, *, migrate=False):
    from django.conf import settings
    from django.utils import timezone
    from .move import move_snapshot
    from .workers import settled, upload_claim

    with upload_claim(snapshot) as lost:
        prefixes = [path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/" for path in snapshot_roots(snapshot)]
        prefix = prefixes[0]
        remote = storage.remote
        live = settled(type(snapshot)).filter(
            pk=snapshot.pk,
            modified_at=snapshot.modified_at,
            crawl_id=snapshot.crawl_id,
            fs_version=snapshot.fs_version,
            crawl__created_by__username=snapshot.created_by.username,
        )

        def check():
            if lost.is_set() or not live.exists():
                raise OSError(f"Snapshot {snapshot.pk} changed during migration")

        check()
        listed = None
        if migrate or settings.ARCHIVE_STORAGE_UPLOAD:
            listed = move_snapshot(remote, prefixes, check=check, require_index=not migrate)
        elif snapshot.fs_migration_needed or hasattr(remote, "snapshot_root") and remote.snapshot_root(prefix[:-1]) != prefix[:-1]:
            return False
        links = set()
        sizes = dict(remote_files(remote, prefix, links=links, listed=listed))
        index = prefix + CONSTANTS.JSONL_INDEX_FILENAME
        legacy = prefix + CONSTANTS.JSON_INDEX_FILENAME
        if index not in sizes and sizes.get(legacy) and (migrate or settings.ARCHIVE_STORAGE_UPLOAD):
            # Convert only the small legacy manifest. The actual outputs
            # stay in object storage throughout the layout migration.
            import tempfile
            from pathlib import Path
            from django.core.files import File as DjangoFile

            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with remote.open(legacy, "rb") as source:
                    (root / CONSTANTS.JSON_INDEX_FILENAME).write_bytes(source.read())
                if not snapshot.convert_index_json_to_jsonl(output_dir=root):
                    raise ValueError(f"Invalid {legacy}")
                check()
                with (root / CONSTANTS.JSONL_INDEX_FILENAME).open("rb") as body:
                    if remote.save(index, DjangoFile(body)) != index:
                        raise FileExistsError(index)
                sizes[index] = remote.size(index)
        if not sizes.get(index) and not (migrate and sizes and not snapshot.downloaded_at):
            return False
        check()
        # A compact root may already be registered on an older snapshot.
        # Publish the version last so an interrupted batch stays discoverable.
        rescan_snapshot(snapshot, storage, restore=migrate, inventory=(prefix, sizes, links), claim=lost)
        if snapshot.fs_migration_needed:
            now = timezone.now()
            if lost.is_set() or not live.update(fs_version=snapshot._fs_current_version(), modified_at=now):
                raise OSError(f"Snapshot {snapshot.pk} changed during migration")
            snapshot.fs_version = snapshot._fs_current_version()
            snapshot.modified_at = now
        return True


def rescan_snapshot(snapshot, storage, *, restore=False, inventory=None, claim=None):
    from archivebox.misc.progress import observe_layout
    from .workers import active_upload, settled

    repair = inventory is not None
    prefix, sizes, links = inventory or snapshot_inventory(snapshot, storage)
    if sizes:
        observe_layout("Storage", snapshot._fs_current_version())
    # Finish reading before writing. Django wraps even a batched bulk_update
    # in a single transaction, so commit each group independently.
    rows = File.objects.filter(snapshot=snapshot)
    seen = set()
    changes = []
    if repair:
        from .inventory import move_file_rows

        # A moved link verifies its logical path, but its body only contains
        # a relative target. Preserve the recorded size for those rows.
        move_file_rows(snapshot, sizes.keys() | links, claim=claim)
    for pk, name, previous in rows.values_list("pk", "path", "size").iterator():
        if name in sizes:
            seen.add(name)
            if sizes[name] != previous:
                changes.append((pk, name, sizes[name]))
    changes.extend((None, name, size) for name, size in sizes.items() if name not in seen)
    owners = {}
    if repair:
        # Only attach owners to objects actually present. A crash before the
        # last batch leaves the missing root discoverable on the next pass.
        index = prefix + CONSTANTS.JSONL_INDEX_FILENAME
        changes.sort(key=lambda change: change[1] == index)
        plugins = {name[len(prefix) :].split("/", 1)[0] for pk, name, _ in changes if pk is None and "/" in name[len(prefix) :]}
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
            live = settled(type(snapshot)).filter(pk=snapshot.pk, fs_version=snapshot.fs_version)
            if repair:
                live = live.filter(modified_at=snapshot.modified_at, crawl_id=snapshot.crawl_id)
            if not live.select_for_update().exists() or (
                claim.is_set() if claim is not None else active_upload(f"core.snapshot:{snapshot.pk}")
            ):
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
    from archivebox.core.models import ArchiveResult, Snapshot
    from .workers import sealed_without_lease, with_snapshot_paths

    # Start peers at different points, then wrap. No node owns a permanent
    # partition, so offline nodes never strand work. Concurrent discoveries
    # converge under the same short snapshot locks as an explicit rescan.
    rows = with_snapshot_paths(sealed_without_lease(Snapshot)).order_by("pk")
    files = File.objects.filter(snapshot_id=OuterRef("pk"))
    # New uploads register the root first. Let the FK lookup stop there
    # instead of checking every key of every healthy capture on every node.
    indexes = files.filter(path__endswith="/" + CONSTANTS.JSONL_INDEX_FILENAME)
    outputs = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"), status="succeeded").exclude(output_files={})
    rows = rows.annotate(
        has_files=Q(downloaded_at__isnull=False) | Q(output_size__gt=0) | Exists(files) | Exists(outputs),
        manifest=Subquery(indexes.values("path")[:1]),
    )
    offset = randrange(rows.count() or 1)
    start = rows.values_list("pk", flat=True)[offset : offset + 1].first()
    if start is None:
        return
    for selection in (rows.filter(pk__gte=start), rows.filter(pk__lt=start)):
        for page in batched(selection.paged_iterator(chunk_size=256), 256):
            candidates = {}
            ambiguous = []
            for snapshot in page:
                # Legacy imports can have a real remote manifest with no
                # download date, output size, results or prior File rows.
                if snapshot.has_retry_plugins or not (snapshot.fs_migration_needed or snapshot.has_files):
                    continue
                if snapshot.manifest and not snapshot.fs_migration_needed:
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
    from .workers import UploadBusy

    repaired = missing = 0
    for snapshot in missing_indexes():
        try:
            if reconcile_snapshot(snapshot, storage):
                repaired += 1
                if repaired % 100 == 0:
                    logger.info("Storage catalog reconciled %d snapshots", repaired)
            else:
                missing += 1
        except UploadBusy:
            continue
        except FileNotFoundError:
            missing += 1
        except Exception:
            logger.exception("Unable to reconcile snapshot %s", snapshot.pk)
    logger.info("Storage catalog reconciled %d snapshots, %d missing index.jsonl", repaired, missing)


def update_storage(snapshots, action, *, batch_size):
    from archivebox.core.collection_dedupe import deduplicate_sealed
    from archivebox.misc.progress import current_progress, observe_layout, track
    from .workers import settled, upload_capture, with_snapshot_paths

    selected = snapshots.filter(pk__in=settled(snapshots.model).values("pk"))
    if action == "backfill":
        from archivebox.core.models import ArchiveResult
        from .inventory import migrate_local, register_snapshots

        # Fetch only the fields needed to resolve historical directory layouts.
        # A single crawl's URL list can otherwise dwarf the entire page.
        selected = with_snapshot_paths(selected.prefetch_related(None))

        batch_size = min(64, max(1, batch_size))
        completed = failed = 0
        rows = track(selected.paged_iterator(chunk_size=batch_size), "Registering files for")
        for page in batched(rows, batch_size):
            verified = []
            for snapshot in page:
                try:
                    migrate_local(snapshot)
                    verified.append(snapshot)
                except Exception as error:
                    click.echo(f"Snapshot {snapshot.pk}: {error}", err=True)
                    failed += 1
            missing = []
            register_snapshots(verified, ArchiveResult, File, selected.db, missing_indexes=missing)
            for pk in missing:
                click.echo(f"Snapshot {pk} has no current local or registered index.jsonl", err=True)
            completed += len(verified) - len(missing)
            failed += len(missing)
            if not (progress := current_progress.get()) or not progress.live:
                click.echo(f"Registered {completed} snapshots through {page[-1].timestamp}")
        if failed:
            raise click.ClickException(f"Storage backfill failed for {failed} snapshots. Check the local layout and index.jsonl.")
        click.echo(f"Storage backfill completed for {completed} snapshots")
        return

    storage = archive_storage()
    if storage.remote is None:
        raise click.ClickException("Configure remote storage in /admin/storage/setup/ before running --storage.")
    completed = failed = 0
    rows = selected.paged_iterator(chunk_size=batch_size)
    if action in ("migrate", "upload"):
        rows = track(rows, "Migrating files for" if action == "migrate" else "Uploading files for")
    for snapshot in rows:
        try:
            if action == "migrate":
                from .inventory import migrate_local

                migrate_local(snapshot)
                if not reconcile_snapshot(snapshot, storage, migrate=True) and not snapshot.output_dir.is_dir():
                    raise FileNotFoundError(snapshot.pk)
            if action in ("upload", "migrate"):
                if upload_capture(snapshot, storage):
                    observe_layout("Storage", snapshot.fs_version)
            else:
                prefix = rescan_snapshot(snapshot, storage, restore=action == "restore")
                if action == "dedupe":
                    for name, _ in storage.children(prefix):
                        storage.restore(f"{prefix}/{name}", recorded=False)
                    if deduplicate_sealed(snapshot.pk).get("errors"):
                        raise OSError("File deduplication failed")
            completed += 1
        except Exception:
            logger.exception("Storage %s failed for %s", action, snapshot.pk)
            failed += 1
    click.echo(f"Storage {action} completed for {completed} snapshots")
    if failed:
        raise click.ClickException(f"Storage {action} failed for {failed} snapshots")
