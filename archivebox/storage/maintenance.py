"""Explicit storage operations for archivebox update."""

import logging
from itertools import batched

import click
from abx_dl.output_files import guess_mimetype
from django.db import transaction

from archivebox.config.constants import CONSTANTS

from .backends import archive_storage, valid_name
from .models import File

logger = logging.getLogger(__name__)


def remote_files(remote, prefix):
    if hasattr(remote, "iter_objects"):
        for name, obj in remote.iter_objects(prefix):
            # A link's object size measures the target string, not the output.
            # Keep the manifest's size for links instead of exposing link bodies.
            if valid_name(name) and not name.endswith(".rclonelink"):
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


def rescan_snapshot(snapshot, storage):
    from .workers import active_upload, settled

    prefix = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    if not valid_name(prefix[:-1]):
        raise ValueError(prefix)
    # Finish listing before taking any database locks. A partial listing must
    # never remove records belonging to a different machine's pending upload.
    sizes = dict(remote_files(storage.remote, prefix))
    if not sizes and snapshot.fs_migration_needed:
        # A cold node has no local directory to select a legacy spelling.
        # Preserve the current layout's precedence and never mix two roots.
        for root in snapshot.storage_path_candidates():
            candidate = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
            if candidate != prefix:
                sizes = dict(remote_files(storage.remote, candidate))
                if sizes:
                    prefix = candidate
                    break
    with transaction.atomic():
        if not settled(type(snapshot)).select_for_update().filter(pk=snapshot.pk).exists() or active_upload(f"core.snapshot:{snapshot.pk}"):
            raise OSError(f"Snapshot {snapshot.pk} is busy")
        rows = File.objects.filter(snapshot=snapshot)
        changed = []
        for entry in rows:
            size = sizes.pop(entry.path.name, None)
            if size is not None and size != entry.size:
                entry.size = size
                changed.append(entry)
        File.objects.bulk_update(changed, ["size"], batch_size=500)
        File.objects.bulk_create(
            [File(snapshot=snapshot, path=name, size=size, mimetype=guess_mimetype(name)) for name, size in sizes.items()],
            batch_size=500,
        )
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
                "crawl__created_by__username",
            )
        )
        batch_size = min(64, max(1, batch_size))
        completed = 0
        for page in batched(selected.paged_iterator(chunk_size=batch_size), batch_size):
            register_snapshots(page, ArchiveResult, File, selected.db)
            completed += len(page)
            click.echo(f"Registered {completed} snapshots through {page[-1].timestamp}")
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
                prefix = rescan_snapshot(snapshot, storage)
                if action in ("restore", "dedupe", "migrate"):
                    for name, _ in list(storage.children(prefix)):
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
