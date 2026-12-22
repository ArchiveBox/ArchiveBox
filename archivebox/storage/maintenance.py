"""Explicit storage operations for archivebox update."""

import logging
from itertools import batched

import click
from abx_dl.output_files import guess_mimetype
from django.db import connections, transaction

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import sqlite_immediate_transaction_mode

from .backends import archive_storage, valid_name
from .inventory import insert_files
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


def rescan_snapshot(snapshot, storage, *, restore=False):
    from .workers import active_upload, settled

    prefix = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    if not valid_name(prefix[:-1]):
        raise ValueError(prefix)
    # Finish listing before taking any database locks. A partial listing must
    # never remove records belonging to a different machine's pending upload.
    links = set()
    sizes = dict(remote_files(storage.remote, prefix, links=links))
    if not sizes and not links and snapshot.fs_migration_needed:
        # A cold node has no local directory to select a legacy spelling.
        # Preserve the current layout's precedence and never mix two roots.
        for root in snapshot.storage_path_candidates():
            candidate = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
            if candidate != prefix:
                sizes = dict(remote_files(storage.remote, candidate, links=links))
                if sizes or links:
                    prefix = candidate
                    break
    # Finish reading before writing. Django wraps even a batched bulk_update
    # in a single transaction, so commit each group independently.
    rows = File.objects.filter(snapshot=snapshot)
    seen = set()
    changes = []
    for pk, name, previous in rows.values_list("pk", "path", "size").iterator():
        if name in sizes:
            seen.add(name)
            if sizes[name] != previous:
                changes.append((pk, name, sizes[name]))
    changes.extend((None, name, size) for name, size in sizes.items() if name not in seen)

    using = rows.db
    connection = connections[using]
    # A restore still needs the busy check when the catalog already matches.
    for batch in batched(changes, 500) if changes else [()]:
        updates = [(size, pk) for pk, name, size in batch if pk is not None]
        missing = {
            name: dict(snapshot_id=snapshot.pk, archiveresult_id=None, path=name, size=size, mimetype=guess_mimetype(name))
            for pk, name, size in batch
            if pk is None
        }
        with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
            if not settled(type(snapshot)).select_for_update().filter(pk=snapshot.pk).exists() or active_upload(
                f"core.snapshot:{snapshot.pk}",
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


def update_storage(snapshots, action, *, batch_size):
    from archivebox.core.collection_dedupe import deduplicate_sealed
    from .workers import settled, upload_capture

    selected = snapshots.filter(pk__in=settled(snapshots.model).values("pk"))
    if action == "backfill":
        from archivebox.core.models import ArchiveResult
        from .inventory import register_snapshots

        # Fetch only the fields needed to resolve historical directory layouts.
        # A single crawl's URL list can otherwise dwarf the entire page.
        selected = (
            selected.prefetch_related(None)
            .select_related("crawl__created_by")
            .only(
                "id",
                "fs_version",
                "timestamp",
                "url",
                "bookmarked_at",
                "created_at",
                "downloaded_at",
                "crawl__created_by__username",
            )
        )
        batch_size = min(64, max(1, batch_size))
        completed = failed = 0
        for page in batched(selected.paged_iterator(chunk_size=batch_size), batch_size):
            missing = []
            register_snapshots(page, ArchiveResult, File, selected.db, missing_indexes=missing)
            for pk in missing:
                click.echo(f"Snapshot {pk} has no registered or local index.jsonl", err=True)
            completed += len(page) - len(missing)
            failed += len(missing)
            click.echo(f"Registered {completed} snapshots through {page[-1].timestamp}")
        if failed:
            raise click.ClickException(
                f"Missing index.jsonl for {failed} snapshots. Run backfill on the capture node or use --storage rescan for remote files.",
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
