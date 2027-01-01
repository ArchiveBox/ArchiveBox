#!/usr/bin/env python3
from __future__ import annotations

__package__ = "archivebox.cli"

import os
import asyncio
import shlex
import time
from itertools import islice
from contextlib import suppress

from typing import TYPE_CHECKING, Any, cast
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

import rich_click as click
from click.exceptions import Exit
from django.core.exceptions import ValidationError

from archivebox.misc.util import enforce_types, docstring
from archivebox.misc.progress import current_progress, migration_progress, track
from archivebox.cli.archivebox_snapshot import snapshot_filter_options

if TYPE_CHECKING:
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl


def _get_snapshot_crawl(snapshot: Snapshot) -> Crawl | None:
    from django.core.exceptions import ObjectDoesNotExist

    try:
        return snapshot.crawl
    except ObjectDoesNotExist:
        return None


def _build_filtered_snapshots_queryset(
    **kwargs,
):
    from archivebox.cli import cli_action_queryset
    from archivebox.cli.archivebox_snapshot import build_snapshot_queryset

    limit = kwargs.pop("limit", None)
    reverse = kwargs.pop("reverse", False)
    from archivebox.core.models import SnapshotQuerySet

    snapshots = cast(SnapshotQuerySet, build_snapshot_queryset(**kwargs))
    if getattr(snapshots, "search_partial", False):
        raise ValueError("Search incomplete. Refusing to update a partial selection.")
    # Keyset paging reads the explicit ordering to choose range predicates.
    # QuerySet.reverse() only flips SQL generation, skipping later pages.
    order = [kwargs.get("sort") or "-created_at", "-id"]
    if reverse:
        order = [field[1:] if field.startswith("-") else f"-{field}" for field in order]
    snapshots = snapshots.order_by(*order)
    if kwargs.get("resume"):
        snapshots = snapshots.filter(**{"timestamp__gte" if reverse else "timestamp__lte": kwargs["resume"]})
    # Share each Crawl object within the page instead of duplicating its
    # potentially collection-sized URL list for every matching snapshot.
    snapshots = snapshots.prefetch_related("crawl__created_by")
    if limit is not None and limit > 0:
        snapshot_ids = list(snapshots.values_list("id", flat=True)[:limit])
        snapshots = snapshots.filter(id__in=snapshot_ids)

    return cli_action_queryset(snapshots, user=kwargs.get("user"))


def run_scheduled_maintenance(*, batch_size: int = 500):
    from archivebox.core.models import Snapshot
    from archivebox.plugins.updates import run_jobs

    process_all_db_snapshots(batch_size=batch_size)
    run_jobs(Snapshot.objects.filter(fs_version=Snapshot.filesystem.current), batch_size=batch_size)


@enforce_types
def update(
    filter_patterns: Iterable[str] = (),
    filter_type: str = "query",
    status: str | None = None,
    url__icontains: str | None = None,
    url__istartswith: str | None = None,
    tag: str | None = None,
    crawl_id: str | None = None,
    folder_id: str | UUID | None = None,
    limit: int | None = None,
    sort: str | None = None,
    search: str | None = None,
    before: float | None = None,
    after: float | None = None,
    resume: str | None = None,
    batch_size: int = 500,
    continuous: bool = False,
    migrate_only: bool = False,
    rescan: bool = False,
    storage: str | None = None,
    reverse: bool = False,
    stop_daemon_stack: bool = True,
    user=None,
    **options,
) -> None:
    """
    Update the database without forcing a filesystem scan by default.

    Use a UI query to select snapshots, or -f exact to match literal URLs.
    Use --migrate-only to migrate known snapshot directories.

    Use --rescan to discover orphan directories and repair known snapshots.
    With filters, --rescan repairs only the selected snapshots.

    Use --storage backfill to register local files and manifests in batches.
    Use --storage rescan to catalog remote files for selected sealed snapshots.
    Use --storage restore to fetch missing files, --storage upload to publish
    local files, or --storage dedupe to restore and deduplicate local files.
    Use --storage migrate offline to restore legacy directories and publish
    the current layout, removing old keys after verification.
    Combine --migrate-only with --storage backfill to register local files
    or --storage migrate to include remote files after layout migration.

    Without snapshot filters, --migrate-only and --rescan also migrate saved
    process environments. Snapshot scans run newest first by default.
    Use --reverse to start with the oldest snapshots.
    """

    from rich import print
    from archivebox.config.django import setup_django

    jobs = tuple(flag for flag, key in job_flags.items() if options.pop(key, False))
    if options:
        raise click.UsageError(f"Unknown update options: {', '.join(options)}")

    setup_django()
    from archivebox.misc.checks import check_migrations

    # This must be the first database operation in `archivebox update`.
    # Old 0.7.x/0.8.x collections may not have current machine/process/crawl
    # tables yet, and even "harmless" runtime-stack bookkeeping uses current
    # ORM models. Apply Django migrations before creating Process rows, checking
    # runtime ownership, queuing retry_at maintenance ticks, or touching any
    # lazy Snapshot.save() filesystem migration path.
    print("[*] Checking the database schema...")
    check_migrations(auto_apply=True)
    from archivebox.cli import get_cli_user

    if user is None:
        user = get_cli_user()

    from archivebox.machine.models import Machine, Process
    from archivebox.storage.maintenance import update_storage
    from django_supervisord_takeover.shutdown_util import (
        foreground_parent_watchdog,
        foreground_shutdown_signals,
        raise_if_shutdown_requested,
    )
    from archivebox.core.takeover_util import foreground_runner, runtime_stack_starting
    from archivebox.workers.supervisord_util import run_runner_worker, supervisord

    def selected_snapshots():
        return _build_filtered_snapshots_queryset(
            user=user,
            filter_patterns=filter_patterns,
            filter_type=filter_type,
            status=status,
            url__icontains=url__icontains,
            url__istartswith=url__istartswith,
            tag=tag,
            crawl_id=crawl_id,
            folder_id=folder_id,
            limit=limit,
            sort=sort,
            search=search,
            before=before,
            after=after,
            resume=resume,
            reverse=reverse,
        )

    if storage:
        combined = migrate_only and storage in ("backfill", "migrate")
        if continuous or jobs or ((rescan or migrate_only) and not combined):
            raise click.UsageError("Run --storage separately or combine --migrate-only with --storage backfill or --storage migrate.")
        if combined and storage == "migrate":
            from archivebox.storage.backends import archive_storage

            if archive_storage().remote is None:
                raise click.ClickException("Configure remote storage in /admin/storage/setup/ before running --storage migrate.")

    if rescan or migrate_only or storage == "migrate":
        from archivebox.core.takeover_util import runtime_stack, runner_gate
        from archivebox.crawls.base_algorithm import live_runner_machines

        owner = runtime_stack().owner()
        runners = runner_gate().live_runner_processes()
        if owner is not None or runners or live_runner_machines().exclude(pk=Machine.current().pk).exists():
            from archivebox.core.models import Snapshot

            # A filtered --migrate-only request against current rows performs
            # no filesystem work (the API uses it to inspect matches without
            # recapturing). Guard the actual migration, not that flag alone.
            # Rescan always needs an offline collection: even current DB rows
            # cannot tell us whether discovery will find legacy directories.
            needs_migration = (
                rescan or storage == "migrate" or selected_snapshots().exclude(fs_version=Snapshot.filesystem.current).exists()
            )
            if needs_migration:
                raise click.ClickException(
                    "Stop the local ArchiveBox server and all other servers and runners sharing this collection "
                    "before filesystem migration/rescan. Run archivebox update --rescan --migrate-only in a stopped collection.",
                )

    if storage and not migrate_only:
        update_storage(selected_snapshots(), storage, batch_size=batch_size)
        return

    command = foreground_runner().current_command(Process.TypeChoices.UPDATE)

    def still_owns_foreground_runner() -> bool:
        from django.db import connections

        try:
            return foreground_runner().owns(command)
        finally:
            connections.close_all()

    def wait_for_turn(*, services: bool = False) -> None:
        raise_if_shutdown_requested()
        foreground_runner().standby(
            command,
            ready=(lambda: not runtime_stack_starting()) if services else None,
        )
        raise_if_shutdown_requested()

    def run_scoped_runner(*args: str) -> None:
        while True:
            wait_for_turn()
            exit_code = run_runner_worker(
                list(args),
                name=f"worker_runner_update_{os.getpid()}",
                keep_running=still_owns_foreground_runner,
            )
            if exit_code == 0:
                return
            if not foreground_runner().owns(command):
                continue
            raise SystemExit(exit_code)

    is_filtered_update = any(
        (
            # A scoped scan must not discover unrelated directories or migrate
            # collection-wide process environments, even without URL filters.
            user is not None and not user.is_superuser and (migrate_only or rescan),
            filter_patterns,
            status,
            url__icontains,
            url__istartswith,
            tag,
            crawl_id,
            folder_id,
            limit,
            sort,
            search,
            before,
            after,
        ),
    )
    touched_snapshot_ids: set[str] = set()
    # A database error can escape mid-batch. Record success only after the
    # command finishes, so a failed migration isn't reported as successful.
    exit_code = 1

    try:
        if rescan and (resume or continuous):
            raise click.UsageError("--rescan cannot be combined with --resume or --continuous; rerun it to resume automatically.")
        if rescan:
            migrate_only = True  # Discovery must not schedule new captures.
        wait_for_turn()

        with foreground_shutdown_signals(), foreground_parent_watchdog():
            # A Process can be unrelated to any Snapshot. Only a collection-wide
            # migration may touch those rows. Do this once, even in continuous mode.
            if migrate_only and not is_filtered_update:
                from archivebox.machine.env_util import migrate_process_env

                print("[*] Phase 1: Migrating saved process environments in the database...")
                with migration_progress("Process.env", database=True):
                    migrated = migrate_process_env(batch_size=batch_size, wait_for_turn=wait_for_turn)
                print(f"[*] Migrated {migrated} process environments.")
            while True:
                if rescan:
                    from archivebox.core.rescan import reconcile_known_snapshots, rescan_snapshots

                    if is_filtered_update:
                        snapshots = selected_snapshots()
                        reconcile_known_snapshots(snapshots, wait_for_turn=wait_for_turn)
                    else:
                        rescan_snapshots(
                            wait_for_turn=wait_for_turn,
                            reverse=reverse,
                            scan_legacy=lambda: drain_old_archive_dirs(batch_size=batch_size, reverse=reverse),
                        )
                # Filtered reconciliation already migrates these directories
                # synchronously; a runner pass would touch sealed rows again.
                do_migrate = not (rescan and is_filtered_update) and (migrate_only or is_filtered_update and not jobs)
                if not do_migrate and not jobs and not rescan:
                    print(
                        "[*] Collection ready. Filesystem migrations remain lazy; use --migrate-only or --rescan for explicit scans.",
                    )

                if do_migrate:
                    if is_filtered_update:
                        print("[*] Processing filtered snapshots from database...")
                        stats = process_filtered_snapshots(
                            user=user,
                            filter_patterns=filter_patterns,
                            filter_type=filter_type,
                            status=status,
                            url__icontains=url__icontains,
                            url__istartswith=url__istartswith,
                            tag=tag,
                            crawl_id=crawl_id,
                            folder_id=folder_id,
                            limit=limit,
                            sort=sort,
                            search=search,
                            before=before,
                            after=after,
                            resume=resume,
                            batch_size=batch_size,
                            queue_for_archiving=not migrate_only,
                            reverse=reverse,
                            wait_for_turn=wait_for_turn,
                        )
                        print_stats(stats)
                        if stats.get("errors"):
                            raise SystemExit(1)
                        touched_snapshot_ids.update(stats.get("snapshot_ids", []))
                    else:
                        print("[*] Phase 2: Selecting database snapshots with stale filesystem versions...")
                        stats = process_all_db_snapshots(
                            batch_size=batch_size,
                            resume=resume,
                            wait_for_turn=wait_for_turn,
                            reverse=reverse,
                            migrate=True,
                        )
                        print_stats(stats)
                    # migrate-only already processed its selected rows above.
                    # Starting a runner also performs recovery, waking unrelated
                    # queued captures; a scoped runner can even execute them.
                    if not migrate_only:
                        print("[*] Phase 3: Running selected captures...")
                        if is_filtered_update:
                            for snapshot_id in sorted(touched_snapshot_ids, reverse=not reverse):
                                run_scoped_runner("--snapshot-id", snapshot_id)
                        else:
                            run_scoped_runner()

                if storage:
                    # Reuse the normal catalog and upload paths. Discovery can
                    # add snapshots, so only select the storage rows afterwards.
                    print("[*] Phase 3: Registering verified snapshot files...")
                    update_storage(selected_snapshots(), storage, batch_size=batch_size)
                if jobs:
                    from archivebox.plugins.updates import run_jobs

                    if (
                        run_jobs(selected_snapshots(), jobs, batch_size=batch_size, command=command, wait_for_turn=wait_for_turn)
                        and not continuous
                    ):
                        raise SystemExit(1)

                if not continuous:
                    break

                print("[yellow]Sleeping 60s before next pass...[/yellow]")
                time.sleep(60)
                resume = None
    except (KeyboardInterrupt, asyncio.CancelledError) as err:
        exit_code = 130
        exact_resume = err.__dict__.get("archivebox_resume")
        resume_cmd = ["archivebox", "update"]
        if user is not None:
            resume_cmd.append(f"--user={user.username}")
        if rescan:
            resume_cmd.append("--rescan")
        if reverse:
            resume_cmd.append("--reverse")
        if migrate_only:
            resume_cmd.append("--migrate-only")
        if storage:
            resume_cmd.extend(["--storage", storage])
        resume_cmd.extend(jobs)
        if batch_size != 500:
            resume_cmd.extend(["--batch-size", str(batch_size)])
        if exact_resume or resume:
            resume_cmd.extend(["--resume", str(exact_resume or resume)])
        if before is not None:
            resume_cmd.extend(["--before", str(before)])
        if after is not None:
            resume_cmd.extend(["--after", str(after)])
        if filter_type != "query":
            resume_cmd.extend(["--filter-type", filter_type])
        if status:
            resume_cmd.extend(["--status", status])
        if url__icontains:
            resume_cmd.extend(["--url__icontains", url__icontains])
        if url__istartswith:
            resume_cmd.extend(["--url__istartswith", url__istartswith])
        if tag:
            resume_cmd.extend(["--tag", tag])
        if crawl_id:
            resume_cmd.extend(["--crawl-id", crawl_id])
        if folder_id:
            resume_cmd.extend(["--folder-id", str(folder_id)])
        if limit:
            resume_cmd.extend(["--limit", str(limit)])
        if sort:
            resume_cmd.extend(["--sort", sort])
        if search:
            resume_cmd.extend(["--search", search])
        resume_cmd.extend(str(pattern) for pattern in filter_patterns)
        print("\n[red][X] archivebox update interrupted.[/red]")
        print("[yellow]Hint: resume this idempotent update with:[/yellow]")
        print(f"    [green]{shlex.join(resume_cmd)}[/green]")
        raise SystemExit(exit_code)
    except (click.ClickException, Exit) as err:
        exit_code = err.exit_code
        raise
    except ValueError:
        # main() presents invalid filter values as Click parameter errors.
        exit_code = click.BadParameter.exit_code
        raise
    except SystemExit as err:
        exit_code = err.code if isinstance(err.code, int) else int(err.code is not None)
        raise
    else:
        exit_code = 0
    finally:
        command.mark_exited(exit_code=exit_code)
        if stop_daemon_stack:
            supervisord().stop_own_supervisord_process()


def drain_old_archive_dirs(
    resume_from: str | None = None,
    batch_size: int = 500,
    reverse: bool = False,
    *,
    directories: list[Path] | None = None,
) -> dict[str, int]:
    """
    Drain old archive/ directories (0.8.x → 0.9.x migration).

    Removes obsolete timestamp symlinks and processes real legacy directories.
    For each old dir found in archive/:
      1. Load or create DB snapshot
      2. Trigger fs migration on save() to move to data/archive/users/{user}/...
      3. Remove the old timestamp path after the verified migration commits

    After this drains, current snapshot data exists only under archive/users/.
    """
    from archivebox.core.models import Snapshot
    from archivebox.config import CONSTANTS
    from archivebox.crawls.models import Crawl
    from django.utils import timezone

    stats = {"processed": 0, "migrated": 0, "queued": 0, "skipped": 0, "invalid": 0, "errors": 0, "removed_symlinks": 0}
    crawl_url_lines: dict[str, list[str]] = {}
    crawl_url_sets: dict[str, set[str]] = {}
    dirty_crawl_ids: set[str] = set()

    def flush_crawl_urls() -> None:
        for crawl_id in tuple(dirty_crawl_ids):
            Crawl.objects.filter(pk=crawl_id).update(
                urls="\n".join(crawl_url_lines[crawl_id]),
                modified_at=timezone.now(),
            )
        dirty_crawl_ids.clear()

    archive_dir = CONSTANTS.ARCHIVE_DIR
    if not archive_dir.exists():
        return stats

    # The background scanner already selected a bounded batch. Don't repeat
    # collection-wide discovery or backfill unrelated crawls for each page.
    last_crawl_id = None
    while directories is None:
        crawl_qs = Crawl.objects.filter(label__startswith="[migration] orphaned").order_by("id")
        if last_crawl_id is not None:
            crawl_qs = crawl_qs.filter(id__gt=last_crawl_id)
        crawl_batch = list(crawl_qs[:batch_size])
        if not crawl_batch:
            break
        for crawl in crawl_batch:
            last_crawl_id = crawl.id
            url_entries = crawl._iter_url_lines()
            existing_urls = {url for _raw_line, url in url_entries if url}
            lines = (crawl.urls or "").splitlines()
            changed = False
            for url in crawl.snapshot_set.order_by("timestamp").values_list("url", flat=True):
                if url not in existing_urls:
                    lines.append(url)
                    existing_urls.add(url)
                    changed = True
            if changed:
                Crawl.objects.filter(pk=crawl.pk).update(urls="\n".join(lines), modified_at=timezone.now())

    # Compatibility timestamp projections are harmful in portable exports and
    # duplicate the obsolete 0.7.x-looking namespace without containing data.
    all_entries = list(track(os.scandir(archive_dir), "Scanning archive", unit="entries")) if directories is None else []
    for entry in track(all_entries, "Checking", len(all_entries), "entries"):
        entry_path = Path(entry.path)
        if entry.is_symlink() and Snapshot.is_legacy_archive_dir(entry_path):
            try:
                target_path = entry_path.resolve(strict=True)
                points_into_current_layout = target_path.is_relative_to(CONSTANTS.USERS_DIR.resolve(strict=True))
            except FileNotFoundError:
                # A dangling projection is ours only if both the snapshot
                # identifier and the timestamp name match an indexed capture.
                target_path = entry_path.resolve(strict=False)
                points_into_current_layout = False
                if target_path.is_relative_to(CONSTANTS.USERS_DIR.resolve()):
                    with suppress(ValueError):
                        points_into_current_layout = Snapshot.objects.filter(pk=UUID(target_path.name), timestamp=entry.name).exists()
            except OSError:
                points_into_current_layout = False

            if points_into_current_layout:
                entry_path.unlink(missing_ok=True)
                stats["removed_symlinks"] += 1

    # Scan real legacy directories only; these still contain data to migrate.
    entries = [
        (float(e.name), e.path)
        for e in all_entries
        if e.is_dir(follow_symlinks=False) and Snapshot.is_legacy_archive_dir(Path(e.path))  # Skip symlinks and 0.9.x roots
    ]
    if directories is not None:
        from archivebox.storage.cleanup import DELETED_AT

        for path in directories:
            # Recheck after queueing. Never follow a new alias or consume
            # metadata that appeared alongside a deletion.
            if path.parent != archive_dir or not Snapshot.is_legacy_archive_dir(path) or path.is_symlink() or not path.is_dir():
                continue
            if os.path.lexists(path / DELETED_AT) or any(
                (path / name).is_symlink() for name in ("index.json", "index.jsonl", "archive.org.txt")
            ):
                continue
            if (path / "index.json").is_file():
                entries.append((float(path.name), str(path)))
    entries.sort(reverse=not reverse)  # Newest first
    print(f"[*] Found {len(entries)} old directories to drain")

    for mtime, entry_path in track(entries, "Migrating", len(entries), "folders"):
        entry_path = Path(entry_path)

        # Resume from timestamp if specified
        if resume_from and (entry_path.name < resume_from if reverse else entry_path.name > resume_from):
            continue

        stats["processed"] += 1

        # Try to load existing snapshot from DB
        snapshot = Snapshot.load_from_directory(entry_path)
        # An old copy may arrive while the runner is deleting or archiving
        # this same snapshot. Background discovery must leave that work alone.
        if directories is not None and snapshot and (snapshot.status != Snapshot.StatusChoices.SEALED or snapshot.retry_at is not None):
            stats["skipped"] += 1
            continue

        if not snapshot:
            # Not in DB - create new snapshot record
            snapshot = Snapshot.create_from_directory(entry_path)
            if not snapshot:
                # Invalid directory - move to invalid/
                Snapshot.move_directory_to_invalid(entry_path)
                stats["invalid"] += 1
                print(f"    [{stats['processed']}] Invalid: {entry_path.name}")
                continue

            try:
                # Snapshot.save() owns URL validation and filesystem/index side
                # effects. Do not use bulk_create() here; it bypasses save().
                snapshot.save(force_insert=True)
                snapshot.migrate_filesystem_to_current_version(source_dir=entry_path)
                if snapshot._imported_dates:
                    Snapshot.objects.filter(pk=snapshot.pk).update(**snapshot._imported_dates)
                    for name, value in snapshot._imported_dates.items():
                        setattr(snapshot, name, value)
                snapshot.write_index_jsonl()
                if directories is not None:
                    # Finish registration like a current-format import. An
                    # uncatalogued index looks interrupted on every later walk.
                    from archivebox.storage.inventory import register_local_snapshot

                    register_local_snapshot(snapshot)

                crawl = _get_snapshot_crawl(snapshot)
                if crawl is not None:
                    crawl_cache_key = str(crawl.id)
                    existing_urls = crawl_url_sets.get(crawl_cache_key)
                    if existing_urls is None:
                        url_entries = crawl._iter_url_lines()
                        existing_urls = {url for _raw_line, url in url_entries if url}
                        crawl_url_sets[crawl_cache_key] = existing_urls
                        crawl_url_lines[crawl_cache_key] = str(crawl.urls or "").splitlines()
                    if snapshot.url not in existing_urls:
                        crawl_url_lines[crawl_cache_key].append(snapshot.url)
                        existing_urls.add(snapshot.url)
                        dirty_crawl_ids.add(crawl_cache_key)

                stats["migrated"] += 1
                if not current_progress.get():
                    print(f"    [{stats['processed']}] Imported orphaned snapshot: {entry_path.name}")
            except Exception as e:
                stats["skipped"] += 1
                stats["errors"] += 1
                print(f"    [{stats['processed']}] Skipped (error: {e}): {entry_path.name}")
            continue

        # Ensure snapshot has a valid crawl (migration 0024 may have failed)
        has_valid_crawl = _get_snapshot_crawl(snapshot) is not None

        if not has_valid_crawl:
            # Create a new crawl (created_by will default to system user)
            crawl = Crawl.objects.create(urls=snapshot.url)
            # Use safe_update() to avoid save() hooks and keep the SQLite
            # write to one statement while the migration loop does filesystem
            # work outside any transaction. The modified_at CAS prevents this
            # repair scan from overwriting a newer Snapshot edit.
            if not snapshot.safe_update(
                {"crawl": crawl},
                refresh=False,
                extra_filter={"modified_at": snapshot.modified_at},
            ):
                stats["skipped"] += 1
                print(f"    [{stats['processed']}] Skipped stale snapshot repair: {entry_path.name}")
                continue
            snapshot.crawl = crawl

        # Check if needs migration (0.8.x → 0.9.x)
        try:
            if snapshot.fs_migration_needed:
                if snapshot.safe_update(
                    {"retry_at": timezone.now(), "modified_at": timezone.now()},
                    refresh=False,
                    extra_filter={"modified_at": snapshot.modified_at},
                ):
                    stats["queued"] += 1
                    if not current_progress.get():
                        print(f"    [{stats['processed']}] Queued filesystem migration: {entry_path.name}")
                else:
                    stats["skipped"] += 1
                    print(f"    [{stats['processed']}] Skipped stale filesystem migration row: {entry_path.name}")
            elif snapshot.status == Snapshot.StatusChoices.SEALED:
                # Restoring a timestamp directory can happen after the indexed
                # row was upgraded. Keep the same copy and verification rules.
                for name in ("index.json", "index.jsonl"):
                    metadata = entry_path / name
                    if metadata.exists() or metadata.is_symlink():
                        snapshot._validate_migration_metadata_identity(metadata)
                snapshot.migrate_filesystem_to_current_version(source_dir=entry_path)
                stats["migrated"] += 1
            else:
                stats["skipped"] += 1
        except Exception as e:
            stats["errors"] += 1
            stats["skipped"] += 1
            print(f"    [{stats['processed']}] Skipped (error: {e}): {entry_path.name}")

        if stats["processed"] % batch_size == 0:
            flush_crawl_urls()

    flush_crawl_urls()
    return stats


def process_all_db_snapshots(
    batch_size: int = 500,
    resume: str | None = None,
    wait_for_turn=None,
    reverse: bool = False,
    migrate: bool = False,
) -> dict[str, int]:
    """Queue only snapshots whose indexed filesystem version is stale."""
    from archivebox.core.filesystem import TIMESTAMP_VERSION
    from archivebox.core.models import Snapshot
    from django.db.models import Q
    from django.utils import timezone

    stats = {"processed": 0, "queued": 0, "migrated": 0, "deferred": 0}
    # Bound the legacy pattern by the version index so patch releases like
    # 0.7.2 are included without testing every current row against a regex.
    queryset = Snapshot.objects.get_queryset().filter(
        Q(fs_version__in=Snapshot.filesystem.paths) | Q(fs_version__lt="0.8.", fs_version__regex=TIMESTAMP_VERSION),
    )
    if resume:
        queryset = queryset.filter(**{"timestamp__gte" if reverse else "timestamp__lte": resume})
    initial_now = timezone.now()
    rows_to_wake = queryset if migrate else queryset.filter(Q(retry_at__isnull=True) | Q(retry_at__gt=initial_now))
    ordered = rows_to_wake.order_by("created_at", "id") if reverse else rows_to_wake.order_by("-created_at", "-id")
    # A legacy collection can share one Crawl containing tens of thousands of
    # URLs. Joining that text once per snapshot inflates a 500-row page to GBs.
    # The maintenance worker loads one full snapshot at a time; queue-only
    # updates need only the CAS version and ordering keys.
    remaining = ordered.only("id", "created_at", "fs_version").paged_iterator(chunk_size=batch_size)
    label = "Migrating" if migrate else "Queueing"
    with migration_progress(label, unit="snapshots") as progress:
        # The unfiltered migration can count stale rows from the fs_version
        # index alone. Never count again as batches change the result set.
        if migrate and not resume:
            with suppress(Exception):
                progress.total = rows_to_wake.count()
        while True:
            if wait_for_turn:
                wait_for_turn()
            batch = list(islice(remaining, batch_size))
            if not batch:
                break
            now = timezone.now()
            updated = 0
            for offset, snapshot in enumerate(batch):
                progress.done = stats["processed"] + offset
                if migrate:
                    from archivebox.services.snapshot_service import run_snapshot_maintenance

                    if wait_for_turn:
                        wait_for_turn()
                    stats["migrated" if run_snapshot_maintenance(str(snapshot.id)) else "deferred"] += 1
                    continue
                updated += int(
                    snapshot.safe_update(
                        {"retry_at": now, "modified_at": now},
                        refresh=False,
                        extra_filter={"fs_version": snapshot.fs_version},
                    ),
                )
            stats["processed"] += len(batch)
            stats["queued"] += updated
            progress.done = stats["processed"]
            if not migrate and not progress.live:
                print(f"    Queued {stats['queued']} stale filesystem snapshots so far...")
    stats["snapshots"] = stats["processed"]
    return stats


def process_filtered_snapshots(
    filter_patterns: Iterable[str],
    filter_type: str,
    status: str | None,
    url__icontains: str | None,
    url__istartswith: str | None,
    tag: str | None,
    crawl_id: str | None,
    limit: int | None,
    sort: str | None,
    search: str | None,
    before: float | None,
    after: float | None,
    resume: str | None,
    batch_size: int,
    folder_id: str | UUID | None = None,
    queue_for_archiving: bool = True,
    reverse: bool = False,
    wait_for_turn=None,
    user=None,
) -> dict[str, Any]:
    """Process snapshots matching filters (DB query only)."""
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    from django.db import DatabaseError

    stats: dict[str, Any] = {"processed": 0, "queued": 0, "errors": 0, "snapshot_ids": []}
    if not queue_for_archiving:
        stats.update(migrated=0, deferred=0)

    snapshots = _build_filtered_snapshots_queryset(
        user=user,
        filter_patterns=filter_patterns,
        filter_type=filter_type,
        status=status,
        url__icontains=url__icontains,
        url__istartswith=url__istartswith,
        tag=tag,
        crawl_id=crawl_id,
        folder_id=folder_id,
        limit=limit,
        sort=sort,
        search=search,
        before=before,
        after=after,
        resume=resume,
        reverse=reverse,
    )

    total = snapshots.count()
    print(f"[*] Found {total} matching snapshots")

    label = "Queueing" if queue_for_archiving else "Migrating"
    for snapshot in track(snapshots.paged_iterator(chunk_size=batch_size), label, total):
        if wait_for_turn and stats["processed"] % batch_size == 0:
            wait_for_turn()
        stats["processed"] += 1

        # Skip snapshots with missing crawl references
        if _get_snapshot_crawl(snapshot) is None:
            stats["errors"] += 1
            print(f"    [!] Snapshot {snapshot.id} has a missing crawl reference")
            continue

        try:
            stats["snapshot_ids"].append(str(snapshot.id))
            update_values = {}
            updated = 0
            if not queue_for_archiving and snapshot.fs_migration_needed:
                from archivebox.services.snapshot_service import run_snapshot_maintenance

                stats["migrated" if run_snapshot_maintenance(str(snapshot.id)) else "deferred"] += 1
            if queue_for_archiving:
                update_values.update(
                    {
                        "status": Snapshot.StatusChoices.QUEUED,
                        "retry_at": timezone.now(),
                        "modified_at": timezone.now(),
                    },
                )
            if update_values:
                # update() is intentionally used instead of save(); save()
                # runs output-dir hooks, which must not happen while SQLite
                # is holding the write lock for this state change. Since this loop reads
                # with paged_iterator() and writes later, modified_at is the CAS
                # guard that prevents stale CLI scans from overwriting a newer
                # runner/admin update to the same snapshot.
                updated = int(
                    snapshot.safe_update(
                        update_values,
                        refresh=False,
                        extra_filter={"modified_at": snapshot.modified_at},
                    ),
                )

            stats["queued"] += updated if queue_for_archiving else 0
        except KeyboardInterrupt as err:
            err.__dict__["archivebox_resume"] = snapshot.timestamp
            raise
        except DatabaseError:
            # A damaged database is not a per-snapshot repair failure.
            raise
        except Exception as e:
            stats["errors"] += 1
            print(f"    [!] Skipping snapshot {snapshot.id}: {e}")
            continue

        if stats["processed"] % batch_size == 0 and not current_progress.get():
            print(f"    [{stats['processed']}/{total}] Processed...")

    return stats


def print_stats(stats: dict):
    click.echo(f"Checked {stats['processed']:,} snapshots.")
    if "migrated" in stats:
        click.echo(f"Filesystem migrations completed: {stats['migrated']:,} · Deferred: {stats['deferred']:,}")
        if stats["deferred"]:
            click.echo("Run archivebox update --migrate-only where the original files are available.")
    else:
        click.echo(f"Queued snapshots: {stats['queued']:,}")
    if stats.get("errors"):
        click.echo(f"Errors: {stats['errors']:,}", err=True)


@click.command()
@click.option("--resume", type=str, help="Resume from timestamp")
@click.option("--batch-size", type=click.IntRange(min=1), default=500, help="Read at most N database rows per maintenance page")
@click.option("--continuous", is_flag=True, help="Run continuously as background worker")
@click.option(
    "--storage",
    type=click.Choice(["backfill", "rescan", "restore", "upload", "dedupe", "migrate"]),
    help="Maintain the file catalog and remote storage for selected sealed snapshots",
)
@click.option("--migrate-only", is_flag=True, help="Migrate snapshot directories and, when unfiltered, saved process environments")
@click.option("--reverse", is_flag=True, help="Process oldest first instead of newest first for explicit scans")
@click.option(
    "--rescan",
    is_flag=True,
    help="Repair metadata in selected snapshots, or scan all directories for orphans when unfiltered (slow, opt-in, safe to restart)",
)
@snapshot_filter_options
@docstring(update.__doc__)
def main(**kwargs):
    from django_supervisord_takeover.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals

    try:
        with foreground_shutdown_signals(), foreground_parent_watchdog():
            update(**kwargs)
    except (ValueError, ValidationError) as err:
        raise click.UsageError(str(err)) from err
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def register_update_jobs():
    from archivebox.plugins.updates import get_update_jobs

    flags = {}
    for flag, plugins in get_update_jobs().items():
        option = click.Option([flag], is_flag=True, help=next(iter(plugins.values()))["help"])
        if any(param.name == option.name or flag in param.opts for param in main.params):
            raise ValueError(f"Duplicate update option {flag}")
        main.params.append(option)
        flags[flag] = option.name
    return flags


job_flags = register_update_jobs()


if __name__ == "__main__":
    main()
