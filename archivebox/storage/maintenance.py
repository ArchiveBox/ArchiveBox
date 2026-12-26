"""Catalog reconciliation and explicit storage operations for archivebox update."""

import logging
from collections import defaultdict
from itertools import batched

import click
from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import sqlite_immediate_transaction_mode

from .backends import archive_storage, valid_name
from .inventory import (
    backfill_file_processes,
    file_process_id,
    file_processes,
    file_record,
    insert_files,
    manifest_files,
    move_file_rows,
    output_mimetype,
    reconcile_result_files,
    snapshot_roots,
)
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


def rescan_snapshot(snapshot, storage, *, migrate=False, restore=False):
    """Register one verified listing under the same claim as uploads and moves."""
    from archivebox.misc.progress import observe_layout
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

        listed = None
        if migrate:
            listed = move_snapshot(remote, prefixes, check=check, require_index=True)
        elif snapshot.fs_migration_needed or hasattr(remote, "snapshot_root") and remote.snapshot_root(prefix[:-1]) != prefix[:-1]:
            raise ValueError(f"Snapshot {snapshot.pk} requires storage migration")
        links = set()
        sizes = dict(remote_files(remote, prefix, links=links, listed=listed))
        index = prefix + CONSTANTS.JSONL_INDEX_FILENAME
        legacy = prefix + CONSTANTS.JSON_INDEX_FILENAME
        if migrate and index not in sizes and sizes.get(legacy):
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
        # A first upload starts with an empty destination. Never register
        # a partial tree just because the snapshot lacks a download date.
        if migrate and not sizes and not links:
            return None
        if not sizes.get(index):
            raise FileNotFoundError(f"Missing index.jsonl for {snapshot.pk}")
        observe_layout("Storage", snapshot._fs_current_version())
        recorded_links = register_inventory(snapshot, prefix, sizes, links, lost, live)
        if restore:
            # Catalog rows may outlive temporary files removed before upload.
            # Restore the listed objects and recorded links from this exact
            # inventory. A failed read of any of them must still fail the command.
            for name in sizes:
                storage.restore(name, recorded=False)
            for name in recorded_links:
                storage.restore(name, recorded=False)
        # A compact root may already be registered on an older snapshot.
        # Publish the version last so an interrupted batch stays discoverable.
        if snapshot.fs_migration_needed:
            now = timezone.now()
            if lost.is_set() or not live.update(fs_version=snapshot._fs_current_version(), modified_at=now):
                raise OSError(f"Snapshot {snapshot.pk} changed during migration")
            snapshot.fs_version = snapshot._fs_current_version()
            snapshot.modified_at = now
        return prefix.rstrip("/")


def register_inventory(snapshot, prefix, sizes, links, claim, live):
    from archivebox.core.models import ArchiveResult

    index = prefix + CONSTANTS.JSONL_INDEX_FILENAME
    # Finish reading before writing. Django wraps even a batched bulk_update
    # in a single transaction, so commit each group independently.
    rows = File.objects.filter(snapshot=snapshot)
    # Use the verified object listing, not a potentially partial local cache.
    # A prior migration can already have registered every key with stale
    # metadata. Reuse the same result projection for both inserts and repairs.
    results = list(
        snapshot.archiveresult_set.with_files()
        .only("pk", "snapshot_id", "plugin", "output_size", "output_mimetypes", "output_path_filter", "modified_at", "process_id")
        .order_by(
            F("end_ts").desc(nulls_last=True),
            "-pk",
        ),
    )
    processes = file_processes(results)
    owners = manifest_files((r.pk, r.plugin, r.output_files) for r in results)
    owners.pop(CONSTANTS.JSONL_INDEX_FILENAME, None)
    observed = {}
    for name, (_, info) in owners.items():
        if prefix + name in sizes:
            observed[name] = sizes[prefix + name], output_mimetype(name, info)
    seen = set()
    recorded_links = set()
    changes = []
    # Links verify a path, but their stored size describes the link itself.
    move_file_rows(snapshot, sizes.keys() | links, claim=claim)
    missing_processes = defaultdict(list)
    for pk, name, previous, mime, process in rows.values_list("pk", "path", "size", "mimetype", "process_id").iterator():
        if name in sizes:
            seen.add(name)
            relative = name[len(prefix) :]
            if process is None and (producer := file_process_id(processes, relative, owners.get(relative, (None,))[0])):
                missing_processes[producer].append(name)
            metadata = observed.get(relative, (sizes[name], mime))
            if metadata != (previous, mime):
                changes.append((pk, name, *metadata))
        elif name in links:
            recorded_links.add(name)
    for name, size in sizes.items():
        if name not in seen:
            changes.append((None, name, size, ""))
    changes.sort(key=lambda change: change[1] == index)

    using = rows.db
    connection = connections[using]
    for batch in batched(changes, 500):
        updates = [(size, mime, pk) for pk, name, size, mime in batch if pk is not None]
        missing = {
            name: file_record(snapshot.pk, name, name[len(prefix) :], size, owners, processes) for pk, name, size, _ in batch if pk is None
        }
        with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
            if claim.is_set() or not live.select_for_update().exists():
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
                        "UPDATE storage_file SET size = %s, mimetype = %s, sha256 = NULL WHERE id = %s AND snapshot_id = %s",
                        [(size, mime, pk.hex, snapshot.pk.hex) for size, mime, pk in updates],
                    )
            elif updates:
                rows.bulk_update([File(pk=pk, size=size, mimetype=mime) for size, mime, pk in updates], ["size", "mimetype", "sha256"])
    if observed or missing_processes:
        if claim.is_set() or not live.exists():
            raise OSError(f"Snapshot {snapshot.pk} changed during file reconciliation")
        backfill_file_processes(rows, missing_processes)
        if observed and reconcile_result_files(results, observed=observed, complete=True):
            files, unattributed = ArchiveResult.recorded_output_sizes(results)
            if not live.update(output_size=sum(files.values()) + unattributed):
                raise OSError(f"Snapshot {snapshot.pk} changed during file reconciliation")
    return recorded_links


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


def root_indexes(files):
    from django.db.models import CharField, Value
    from django.db.models.functions import Cast, Concat, Replace

    # responses/index.jsonl and other plugin indexes are not publication
    # markers. Limit the lookup to this snapshot's compact root directory.
    directory = Replace(Cast(OuterRef("pk"), CharField()), Value("-"), Value(""))
    suffix = Concat(Value("/"), directory, Value("/" + CONSTANTS.JSONL_INDEX_FILENAME))
    return files.filter(path__endswith=suffix)


def missing_indexes():
    from random import randrange
    from django.db.models import Q, Subquery
    from archivebox.core.models import ArchiveResult, Snapshot
    from .workers import sealed_without_lease, with_snapshot_paths

    rows = with_snapshot_paths(sealed_without_lease(Snapshot)).order_by("pk")
    files = File.objects.filter(snapshot_id=OuterRef("pk"))
    indexes = root_indexes(files)
    outputs = ArchiveResult.objects.filter(
        ~Q(legacy_output_files={}) | Q(file_links__isnull=False),
        snapshot_id=OuterRef("pk"),
        status="succeeded",
    )
    rows = rows.annotate(
        has_files=Q(downloaded_at__isnull=False) | Q(output_size__gt=0) | Exists(files) | Exists(outputs),
        manifest=Subquery(indexes.values("path")[:1]),
    )

    # A dense block of old IDs can follow millions of healthy rows. Sampling
    # the whole collection would send nearly every worker to the same block.
    # Wrap once so peer downtime never strands work.
    legacy = ~Q(fs_version=Snapshot._fs_current_version())
    empty = legacy & Q(output_size=0) & ~Exists(files) & ~Exists(outputs)

    def selections():
        # Empty imports may contain a real remote manifest. Check those
        # prefixes after handling known outputs on every pass.
        for selection, offsets in (
            (rows.exclude(empty), rows.filter(legacy, output_size__gt=0)),
            (rows.filter(empty), rows.filter(legacy, output_size=0)),
        ):
            offset = randrange(offsets.count() or 1)
            start = offsets.values_list("pk", flat=True)[offset : offset + 1].first()
            if start is None:
                yield selection
            else:
                yield selection.filter(pk__gte=start)
                yield selection.filter(pk__lt=start)

    for selection in selections():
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
                    # A previous owner's path can have the same UUID suffix.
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
    from django.conf import settings
    from .workers import UploadBusy

    repaired = missing = 0
    for snapshot in missing_indexes():
        try:
            if snapshot.fs_migration_needed and not settings.ARCHIVE_STORAGE_UPLOAD:
                continue
            if rescan_snapshot(snapshot, storage, migrate=settings.ARCHIVE_STORAGE_UPLOAD):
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
        from .inventory import backfill_result_files, migrate_local, register_snapshots

        # Fetch only the fields needed to resolve historical directory layouts.
        # A single crawl's URL list can otherwise dwarf the entire page.
        # Paused and queued snapshots can also have finished hook reports.
        # Only settled snapshots are eligible for filesystem registration.
        selected = with_snapshot_paths(snapshots.prefetch_related(None)).annotate(
            _settled=Exists(settled(snapshots.model).filter(pk=OuterRef("pk"))),
        )

        batch_size = min(64, max(1, batch_size))
        completed = failed = 0
        rows = track(selected.paged_iterator(chunk_size=batch_size), "Registering files for")
        for page in batched(rows, batch_size):
            backfill_result_files(page, selected.db)
            verified = []
            for snapshot in page:
                if not snapshot._settled:
                    continue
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
                if not rescan_snapshot(snapshot, storage, migrate=True, restore=True) and not snapshot.output_dir.is_dir():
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
