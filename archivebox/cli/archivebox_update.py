#!/usr/bin/env python3
from __future__ import annotations

__package__ = "archivebox.cli"

import os
import asyncio
import shlex
import time
from itertools import islice
from contextlib import suppress

from typing import TYPE_CHECKING, Any
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

import rich_click as click

from archivebox.misc.util import enforce_types, docstring
from archivebox.misc.progress import current_progress, migration_progress, track
from archivebox.cli.archivebox_snapshot import snapshot_filter_options

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl


def _get_snapshot_crawl(snapshot: Snapshot) -> Crawl | None:
    from django.core.exceptions import ObjectDoesNotExist

    try:
        return snapshot.crawl
    except ObjectDoesNotExist:
        return None


def _get_search_indexing_plugins() -> list[str]:
    from archivebox.config.common import get_config
    from archivebox.plugins.hooks import discover_hooks
    from archivebox.plugins.discovery import get_search_backends

    available_backends = set(get_search_backends())
    return sorted(
        plugin_name
        for plugin_name in {
            hook.parent.name
            for hook in discover_hooks("Snapshot", config=get_config())
            if hook.parent.name.startswith("search_backend_") and "index" in hook.name.lower()
        }
        if plugin_name.startswith("search_backend_") and plugin_name.removeprefix("search_backend_") in available_backends
    )


def _build_filtered_snapshots_queryset(
    **kwargs,
):
    from archivebox.cli.archivebox_snapshot import build_snapshot_queryset

    limit = kwargs.pop("limit", None)
    reverse = kwargs.pop("reverse", False)
    snapshots = build_snapshot_queryset(**kwargs)
    snapshots = snapshots.order_by(kwargs.get("sort") or "-created_at", "-id")
    if reverse:
        snapshots = snapshots.reverse()
    if kwargs.get("resume"):
        snapshots = snapshots.filter(**{"timestamp__gte" if reverse else "timestamp__lte": kwargs["resume"]})
    # Share each Crawl object within the page instead of duplicating its
    # potentially collection-sized URL list for every matching snapshot.
    snapshots = snapshots.prefetch_related("crawl__created_by")
    if limit is not None and limit > 0:
        snapshot_ids = list(snapshots.values_list("id", flat=True)[:limit])
        snapshots = snapshots.filter(id__in=snapshot_ids)

    return snapshots


def reindex_snapshots(
    snapshots: QuerySet[Snapshot, Snapshot],
    *,
    search_plugins: list[str],
    batch_size: int,
    collect_ids: bool = False,
    reverse: bool = False,
    wait_for_turn=None,
    owner_process_id: UUID | None = None,
    command=None,
    refresh_local: bool = False,
) -> dict[str, Any]:
    from django.db.models import Exists, OuterRef, Q, Value
    from django.utils import timezone

    from archivebox.cli.archivebox_extract import run_plugins
    from archivebox.config import CONSTANTS
    from archivebox.config.common import get_config
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.core.takeover_util import command_owns_foreground_runner, foreground_extraction, runtime_stack_starting
    from archivebox.plugins.services import ensure_plugin_services, get_plugin_services

    # Search backfill is the one maintenance hook allowed to execute without
    # reopening a Snapshot. Restrict that exception to already-sealed rows;
    # every open lifecycle state remains owned by the normal runner lifecycle.
    snapshots = snapshots.filter(status=Snapshot.StatusChoices.SEALED)

    stats: dict[str, Any] = {"processed": 0, "requested": 0, "queued": 0, "reindexed": 0, "snapshot_ids": []}
    print(f"[*] Reindexing with: {', '.join(search_plugins)}")

    completed_statuses = [ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS]
    if owner_process_id is not None:
        stats["failed"] = 0
    result_owner_id = command.id if command is not None else owner_process_id

    for plugin_name in search_plugins:
        service_backed = command is not None and bool(get_plugin_services(get_config(), context="command", plugin_names={plugin_name}))
        results_for_snapshot = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"), plugin=plugin_name)
        local_index = None
        if refresh_local and service_backed and plugin_name == "search_backend_sonic":
            from django.conf import settings
            from archivebox.search.sonic import SonicIndex

            # A local refresh must preserve even a failed capture's history.
            # On remote storage avoid running the crawl machinery altogether,
            # as a cold cache must never publish replacement manifests.
            local_index = SonicIndex(get_config())
            existing = Value(True) if "archive_remote" in settings.STORAGES else Exists(results_for_snapshot)
            candidates = snapshots.annotate(refresh_index=existing)
        else:
            candidates = snapshots.exclude(Exists(results_for_snapshot.filter(status__in=completed_statuses)))
        candidates = candidates.order_by("created_at", "id") if reverse else candidates.order_by("-created_at", "-id")
        remaining = candidates.select_related(None).only("id", "timestamp", "created_at").paged_iterator(chunk_size=batch_size)
        backend = plugin_name.removeprefix("search_backend_")
        # Keep the same reporting clock when individual batches finish in
        # less than one reporting interval but the full reindex takes hours.
        with migration_progress(f"Queueing {backend}", unit="snapshots") as progress:
            while True:
                progress.reset(f"Queueing {backend}")
                if wait_for_turn:
                    wait_for_turn()
                batch = []
                for snapshot in islice(remaining, batch_size):
                    batch.append(snapshot)
                    progress.done = len(batch)
                if not batch:
                    break
                snapshot_ids = {snapshot.id for snapshot in batch}
                stats["processed"] += len(batch)
                stats["requested"] += len(batch)
                if collect_ids:
                    stats["snapshot_ids"].extend(str(snapshot.id) for snapshot in batch)
                completed = set()
                failed = set()
                pending = snapshot_ids
                while pending:
                    interrupted = False

                    def keep_running() -> bool:
                        nonlocal interrupted
                        interrupted = (
                            interrupted
                            or not command_owns_foreground_runner(command, data_dir=CONSTANTS.DATA_DIR)
                            or runtime_stack_starting(data_dir=CONSTANTS.DATA_DIR)
                        )
                        return not interrupted

                    if service_backed and wait_for_turn is not None:
                        wait_for_turn(services=True)
                    # Share takeover handling with ordinary backfill but keep
                    # completion local. A preexisting DB success cannot prove it.
                    if local_index and (refresh := {s.pk for s in batch if s.pk in pending and s.refresh_index}):
                        from archivebox.storage.workers import settled, with_snapshot_paths

                        ensure_plugin_services(get_config(), plugin_names={plugin_name}, reason="reindex", keep_running=keep_running)
                        with foreground_extraction(command):
                            for snapshot in with_snapshot_paths(settled(Snapshot).filter(pk__in=refresh)):
                                if not keep_running():
                                    break
                                try:
                                    indexed = local_index.index(snapshot)
                                except Exception as err:
                                    click.echo(f"Failed to index {snapshot.pk}: {err}", err=True)
                                    indexed = False
                                (completed if indexed else failed).add(snapshot.pk)
                        if not interrupted:
                            failed.update(refresh - completed)
                        pending = pending - completed - failed
                        if interrupted or not pending:
                            continue
                    batch_started_at = timezone.now() if result_owner_id is not None else None
                    # The candidate query changes as results are saved. Use the
                    # bounded request we actually have, without rerunning it for COUNT.
                    progress.reset(f"Indexing {backend} batch", len(pending))
                    exit_code = run_plugins(
                        args=(),
                        records=[{"type": "Snapshot", "id": str(snapshot.id)} for snapshot in batch if snapshot.id in pending],
                        plugins=plugin_name,
                        reindex=True,
                        wait=True,
                        emit_results=False,
                        show_progress=False,
                        keep_running=keep_running if service_backed else None,
                        service_scope=foreground_extraction(command) if service_backed else None,
                    )
                    if exit_code != 0:
                        raise SystemExit(exit_code)

                    # A takeover leaves only work without a terminal fact unfinished.
                    # Count a real hook failure before yielding, even in a mixed batch.
                    outcomes = Q(status__in=completed_statuses)
                    if batch_started_at is not None:
                        outcomes |= Q(
                            status=ArchiveResult.StatusChoices.FAILED,
                            process__parent_id=result_owner_id,
                            process__started_at__gte=batch_started_at,
                        )
                    results = ArchiveResult.objects.filter(outcomes, snapshot_id__in=pending, plugin=plugin_name).values_list(
                        "snapshot_id",
                        "status",
                    )
                    for snapshot_id, result_status in results:
                        (completed if result_status in completed_statuses else failed).add(snapshot_id)
                    failed.difference_update(completed)
                    if not interrupted:
                        break
                    pending = pending - completed - failed
                stats["reindexed"] += len(completed)
                if owner_process_id is not None:
                    stats["failed"] += len(failed)
                if not progress.live:
                    print(f"    [{plugin_name}] completed {len(completed)} of {len(batch)} requested index runs")
    return stats


def run_scheduled_maintenance(*, batch_size: int = 500) -> dict[str, Any]:
    """Queue stale filesystem rows and backfill missing search facts."""
    from archivebox.core.models import Snapshot

    filesystem_stats = process_all_db_snapshots(batch_size=batch_size)
    search_plugins = _get_search_indexing_plugins()
    search_stats = (
        reindex_snapshots(
            Snapshot.objects.filter(fs_version=Snapshot._fs_current_version()),
            search_plugins=search_plugins,
            batch_size=batch_size,
        )
        if search_plugins
        else {"processed": 0, "requested": 0, "queued": 0, "reindexed": 0, "snapshot_ids": []}
    )
    return {"filesystem": filesystem_stats, "search": search_stats}


@enforce_types
def update(
    filter_patterns: Iterable[str] = (),
    filter_type: str = "exact",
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
    index_only: bool = False,
    migrate_only: bool = False,
    rescan: bool = False,
    storage: str | None = None,
    reverse: bool = False,
    stop_daemon_stack: bool = True,
    *,
    _fail_on_index_error: bool = False,
) -> None:
    """
    Update the database without forcing a filesystem scan by default.

    Use --migrate-only to migrate known snapshot directories or --index-only
    to reconcile snapshot assets and metadata and backfill search.

    Use --rescan to discover orphan directories and repair known snapshots.
    With filters, --rescan repairs only the selected snapshots.

    Use --storage backfill to register local files and manifests in batches.
    Use --storage rescan to catalog remote files for selected sealed snapshots.
    Use --storage restore to fetch missing files, --storage upload to publish
    local files, or --storage dedupe to restore and deduplicate local files.
    Use --storage migrate offline to restore legacy directories and publish
    the current layout. The original remote objects are retained.

    Without snapshot filters, --migrate-only and --rescan also migrate saved
    process environments. Snapshot scans run newest first by default.
    Use --reverse to start with the oldest snapshots.
    """

    from rich import print
    from archivebox.config import CONSTANTS
    from archivebox.config.django import setup_django

    setup_django()
    from archivebox.misc.checks import check_migrations

    # This must be the first database operation in `archivebox update`.
    # Old 0.7.x/0.8.x collections may not have current machine/process/crawl
    # tables yet, and even "harmless" runtime-stack bookkeeping uses current
    # ORM models. Apply Django migrations before creating Process rows, checking
    # runtime ownership, queuing retry_at maintenance ticks, or touching any
    # lazy Snapshot.save() filesystem migration path.
    print("[*] Checking for pending migrations...")
    check_migrations(auto_apply=True)

    from archivebox.machine.models import Process
    from archivebox.core.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals, raise_if_shutdown_requested
    from archivebox.core.takeover_util import (
        command_owns_foreground_runner,
        current_command,
        standby_until_foreground_runner_needed,
        runtime_stack_starting,
    )
    from archivebox.workers.supervisord_util import run_runner_worker, stop_own_supervisord_process

    def selected_snapshots():
        return _build_filtered_snapshots_queryset(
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
        if rescan or continuous or migrate_only or index_only:
            raise click.UsageError("Run --storage separately from --rescan, --continuous, --migrate-only and --index-only.")

    if rescan or migrate_only or storage == "migrate":
        from archivebox.core.takeover_util import runtime_stack_owner, live_runner_processes, remote_runner_active

        owner = runtime_stack_owner(data_dir=CONSTANTS.DATA_DIR)
        runners = live_runner_processes(data_dir=CONSTANTS.DATA_DIR)
        if owner is not None or runners or remote_runner_active():
            from archivebox.core.models import Snapshot

            # A filtered --migrate-only request against current rows performs
            # no filesystem work (the API uses it to inspect matches without
            # recapturing). Guard the actual migration, not that flag alone.
            # Rescan always needs an offline collection: even current DB rows
            # cannot tell us whether discovery will find legacy directories.
            needs_migration = (
                rescan or storage == "migrate" or selected_snapshots().exclude(fs_version=Snapshot._fs_current_version()).exists()
            )
            if needs_migration:
                raise click.ClickException(
                    "Stop the local ArchiveBox server and all other servers and runners sharing this collection "
                    "before filesystem migration/rescan. Run archivebox update --rescan --migrate-only in a stopped collection.",
                )

    if storage:
        from archivebox.storage.maintenance import update_storage

        update_storage(selected_snapshots(), storage, batch_size=batch_size)
        return

    command = current_command(Process.TypeChoices.UPDATE, data_dir=CONSTANTS.DATA_DIR)

    def still_owns_foreground_runner() -> bool:
        from django.db import connections

        try:
            return command_owns_foreground_runner(command, data_dir=CONSTANTS.DATA_DIR)
        finally:
            connections.close_all()

    def wait_for_turn(*, services: bool = False) -> None:
        raise_if_shutdown_requested()
        standby_until_foreground_runner_needed(
            command,
            data_dir=CONSTANTS.DATA_DIR,
            ready=(lambda: not runtime_stack_starting(data_dir=CONSTANTS.DATA_DIR)) if services else None,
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
            if not command_owns_foreground_runner(command, data_dir=CONSTANTS.DATA_DIR):
                continue
            raise SystemExit(exit_code)

    is_filtered_update = any(
        (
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

                print("[*] Migrating Process.env...")
                with migration_progress("Process.env", database=True):
                    migrated = migrate_process_env(batch_size=batch_size, wait_for_turn=wait_for_turn)
                print(f"[*] Migrated {migrated} process environments.")
            while True:
                if rescan:
                    from archivebox.core.rescan import reconcile_known_snapshots, rescan_snapshots

                    if is_filtered_update:
                        snapshots = selected_snapshots()
                        reconcile_known_snapshots(snapshots, wait_for_turn=wait_for_turn, repair_unattributed_size=True)
                    else:
                        rescan_snapshots(
                            wait_for_turn=wait_for_turn,
                            reverse=reverse,
                            scan_legacy=lambda: drain_old_archive_dirs(batch_size=batch_size, reverse=reverse),
                        )
                # Filtered reconciliation already migrates these directories
                # synchronously; a runner pass would touch sealed rows again.
                do_migrate = not (rescan and is_filtered_update) and (migrate_only or is_filtered_update and not index_only)
                do_index = index_only
                if not do_migrate and not do_index and not rescan:
                    print(
                        "[*] Collection ready. Filesystem migrations remain lazy; use --migrate-only, --index-only, or --rescan for explicit scans.",
                    )

                if do_migrate:
                    if is_filtered_update:
                        print("[*] Processing filtered snapshots from database...")
                        stats = process_filtered_snapshots(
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
                        stats_combined = {"phase1": {}, "phase2": {}}

                        print("[*] Phase 2: Selecting database snapshots with stale filesystem versions...")
                        stats_combined["phase2"] = process_all_db_snapshots(
                            batch_size=batch_size,
                            resume=resume,
                            wait_for_turn=wait_for_turn,
                            reverse=reverse,
                            migrate=True,
                        )
                        print_combined_stats(stats_combined)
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

                if do_index:
                    from archivebox.core.rescan import reconcile_known_snapshots

                    snapshots = _build_filtered_snapshots_queryset(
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
                    reconcile_known_snapshots(snapshots, wait_for_turn=wait_for_turn)
                    search_plugins = _get_search_indexing_plugins()
                    if not search_plugins:
                        print("[*] No search indexing plugins are available, nothing to backfill.")
                    else:
                        snapshots = _build_filtered_snapshots_queryset(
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
                        stats = reindex_snapshots(
                            snapshots,
                            search_plugins=search_plugins,
                            batch_size=batch_size,
                            collect_ids=is_filtered_update,
                            reverse=reverse,
                            wait_for_turn=wait_for_turn,
                            owner_process_id=command.id if _fail_on_index_error else None,
                            command=command,
                            refresh_local=not continuous,
                        )
                        print_index_stats(stats)
                        touched_snapshot_ids.update(stats.get("snapshot_ids", []))
                        # Only an explicit finite CLI invocation fails on partial results.
                        if stats.get("failed") and not continuous:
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
        if rescan:
            resume_cmd.append("--rescan")
        if reverse:
            resume_cmd.append("--reverse")
        if migrate_only:
            resume_cmd.append("--migrate-only")
        if index_only:
            resume_cmd.append("--index-only")
        if batch_size != 500:
            resume_cmd.extend(["--batch-size", str(batch_size)])
        if exact_resume or resume:
            resume_cmd.extend(["--resume", str(exact_resume or resume)])
        if before is not None:
            resume_cmd.extend(["--before", str(before)])
        if after is not None:
            resume_cmd.extend(["--after", str(after)])
        if filter_type != "exact":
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
    except (click.ClickException, click.exceptions.Exit) as err:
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
            stop_own_supervisord_process()


def drain_old_archive_dirs(resume_from: str | None = None, batch_size: int = 500, reverse: bool = False) -> dict[str, int]:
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

    archive_dir = CONSTANTS.ARCHIVE_DIR
    if not archive_dir.exists():
        return stats

    last_crawl_id = None
    while True:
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
    all_entries = list(track(os.scandir(archive_dir), "Scanning archive", unit="entries"))
    for entry in track(all_entries, "Checking", len(all_entries), "entries"):
        entry_path = Path(entry.path)
        if entry.is_symlink() and Snapshot.is_legacy_archive_dir(entry_path):
            try:
                target_path = entry_path.resolve(strict=True)
                points_into_current_layout = target_path.is_relative_to(CONSTANTS.USERS_DIR.resolve(strict=True))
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
                snapshot.status = Snapshot.StatusChoices.SEALED
                snapshot.retry_at = None
                # Snapshot.save() owns URL validation and filesystem/index side
                # effects. Do not use bulk_create() here; it bypasses save().
                snapshot.save(force_insert=True)
                snapshot.migrate_filesystem_to_current_version(source_dir=entry_path)
                if snapshot._imported_dates:
                    Snapshot.objects.filter(pk=snapshot.pk).update(**snapshot._imported_dates)
                    for name, value in snapshot._imported_dates.items():
                        setattr(snapshot, name, value)
                snapshot.write_index_jsonl()

                crawl = _get_snapshot_crawl(snapshot)
                if crawl is not None:
                    crawl_cache_key = str(crawl.id)
                    existing_urls = crawl_url_sets.get(crawl_cache_key)
                    if existing_urls is None:
                        url_entries = crawl._iter_url_lines()
                        existing_urls = {url for _raw_line, url in url_entries if url}
                        crawl_url_sets[crawl_cache_key] = existing_urls
                        crawl_url_lines[crawl_cache_key] = (crawl.urls or "").splitlines()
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
            else:
                stats["skipped"] += 1
        except Exception as e:
            stats["skipped"] += 1
            print(f"    [{stats['processed']}] Skipped (error: {e}): {entry_path.name}")

        if stats["processed"] % batch_size == 0:
            for crawl_id in tuple(dirty_crawl_ids):
                Crawl.objects.filter(pk=crawl_id).update(
                    urls="\n".join(crawl_url_lines[crawl_id]),
                    modified_at=timezone.now(),
                )
            dirty_crawl_ids.clear()

    for crawl_id in tuple(dirty_crawl_ids):
        Crawl.objects.filter(pk=crawl_id).update(
            urls="\n".join(crawl_url_lines[crawl_id]),
            modified_at=timezone.now(),
        )
    dirty_crawl_ids.clear()
    return stats


def process_all_db_snapshots(
    batch_size: int = 500,
    resume: str | None = None,
    wait_for_turn=None,
    reverse: bool = False,
    migrate: bool = False,
) -> dict[str, int]:
    """Queue only snapshots whose indexed filesystem version is stale."""
    from archivebox.core.models import Snapshot
    from django.db.models import Q
    from django.utils import timezone

    stats = {
        "processed": 0,
        "scanned_dirs": 0,
        "updated_json": 0,
        "updated_db": 0,
        "queued": 0,
        "sealed": 0,
        "crawls_sealed": 0,
    }
    queryset = Snapshot.objects.filter(fs_version__in=Snapshot._FS_VERSION_MIGRATION_PATHS)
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
        if progress.live and migrate and not resume:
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
                    from archivebox.workers.runner import run_snapshot_maintenance

                    if wait_for_turn:
                        wait_for_turn()
                    run_snapshot_maintenance(str(snapshot.id))
                    continue
                updated += int(
                    snapshot.safe_update(
                        {"retry_at": now, "modified_at": now},
                        refresh=False,
                        extra_filter={"fs_version": snapshot.fs_version},
                    ),
                )
            stats["processed"] += len(batch)
            stats["updated_db"] += updated
            stats["queued"] += updated
            progress.done = stats["processed"]
            if not progress.live:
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
) -> dict[str, Any]:
    """Process snapshots matching filters (DB query only)."""
    from archivebox.core.models import Snapshot
    from django.utils import timezone

    from django.db import DatabaseError

    stats: dict[str, Any] = {"processed": 0, "updated_json": 0, "updated_db": 0, "queued": 0, "errors": 0, "snapshot_ids": []}

    snapshots = _build_filtered_snapshots_queryset(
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
                from archivebox.workers.runner import run_snapshot_maintenance

                run_snapshot_maintenance(str(snapshot.id))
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
                # is holding the write lock for this state change. Index-only
                # maintenance goes through reindex_snapshots/run_plugins instead
                # so paused snapshots keep status=paused while only their
                # targeted search ArchiveResult rows run. Since this loop reads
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
                stats["updated_db"] += updated

            stats["queued"] += updated if queue_for_archiving else 0
        except KeyboardInterrupt as err:
            err.archivebox_resume = snapshot.timestamp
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
    """Print statistics for filtered mode."""
    from rich import print

    print(f"""
[green]{"Update finished with errors" if stats.get("errors") else "Update Complete"}[/green]
  Scanned rows:     {stats["processed"]}
  Updated JSON:     {stats.get("updated_json", 0)}
  Updated DB rows:  {stats.get("updated_db", 0)}
  Queued snapshots: {stats["queued"]}
  Errors:           {stats.get("errors", 0)}
""")


def print_combined_stats(stats_combined: dict):
    """Print statistics for full mode."""
    from rich import print

    s1 = stats_combined["phase1"]
    s2 = stats_combined["phase2"]

    print(f"""
[green]Archive Update Complete[/green]

Phase 1 (Drain Old Dirs):
  Scanned dirs:     {s1.get("processed", 0)}
  Moved files:      {s1.get("migrated", 0)}
  Skipped dirs:     {s1.get("skipped", 0)}
  Invalid dirs:     {s1.get("invalid", 0)}

Phase 2 (Process DB):
  Scanned dirs:     {s2.get("scanned_dirs", 0)}
  Updated JSON:     {s2.get("updated_json", 0)}
  Updated DB rows:  {s2.get("updated_db", 0)}
  Sealed snapshots: {s2.get("sealed", 0)}
  Sealed crawls:    {s2.get("crawls_sealed", 0)}
""")


def print_index_stats(stats: dict[str, Any]) -> None:
    from rich import print

    completed = stats["reindexed"]
    failed = stats.get("failed")
    other = stats["requested"] - completed - (failed or 0)
    heading = "[yellow]Search Reindex Incomplete[/yellow]" if failed or other else "[green]Search Reindex Complete[/green]"
    print(f"""
{heading}
  Selected index runs:  {stats["processed"]}
  Requested runs:       {stats["requested"]}
  Completed index runs: {completed}
  Failed index runs:    {failed if failed is not None else "not attributed"}
  Skipped or unconfirmed: {other}
""")


@click.command()
@click.option("--resume", type=str, help="Resume from timestamp")
@click.option("--batch-size", type=click.IntRange(min=1), default=500, help="Read at most N database rows per maintenance page")
@click.option("--continuous", is_flag=True, help="Run continuously as background worker")
@click.option(
    "--storage",
    type=click.Choice(["backfill", "rescan", "restore", "upload", "dedupe", "migrate"]),
    help="Maintain the file catalog and remote storage for selected sealed snapshots",
)
@click.option("--index-only", is_flag=True, help="Refresh local Sonic and backfill missing search indexes from archived content")
@click.option("--migrate-only", is_flag=True, help="Migrate snapshot directories and, when unfiltered, saved process environments")
@click.option("--reverse", is_flag=True, help="Process oldest first instead of newest first for explicit scans")
@click.option(
    "--rescan",
    is_flag=True,
    help="Repair metadata in selected snapshots, or scan all directories for orphans when unfiltered (slow, opt-in, safe to restart)",
)
@snapshot_filter_options(default_filter_type="exact")
@docstring(update.__doc__)
def main(**kwargs):
    from archivebox.core.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals

    try:
        with foreground_shutdown_signals(), foreground_parent_watchdog():
            update(**kwargs, _fail_on_index_error=True)
    except ValueError as err:
        raise click.BadParameter(str(err), param_hint="--status") from err
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
