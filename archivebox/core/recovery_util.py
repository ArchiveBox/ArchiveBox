from __future__ import annotations

import logging

from django.utils import timezone
from rich.console import Console

logger = logging.getLogger(__name__)


def is_postgres_disconnect(error: BaseException | None) -> bool:
    from django.db import OperationalError, connection

    # Broken sockets can lack a SQLSTATE. Server-side query failures such
    # as timeouts or deadlocks must still propagate to the caller.
    if not isinstance(error, OperationalError) or connection.vendor != "postgresql":
        return False
    code = getattr(error.__cause__, "sqlstate", None)
    return not code or code.startswith(("08", "57P0"))


def recover_orchestrator_state(*, include_plugins: bool = False, crawl_id: str | None = None) -> dict[str, int]:
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process
    from archivebox.crawls.locks import owned_crawl_ids, recover_expired_crawl_processes
    from django.db.models import Exists, OuterRef, Q, Subquery, Value
    from django.db.models.functions import Coalesce

    now = timezone.now()
    recovery_console = Console(stderr=True, highlight=False, soft_wrap=True)
    crawl_filter = {"id": crawl_id} if crawl_id else {}
    snapshot_filter = {"crawl_id": crawl_id} if crawl_id else {}
    # A new local runner proves nothing about live owners on other nodes.
    # Keep the exclusion in SQL so each repair checks current ownership.
    recover_expired_crawl_processes()
    owners = owned_crawl_ids(live_only=True)
    crawls = Crawl.objects.exclude(pk__in=owners)
    snapshots = Snapshot.objects.exclude(crawl_id__in=owners)
    cleaned = {
        "processes_stale_running": 0 if crawl_id else Process.cleanup_stale_running(),
        "processes_orphaned_workers": 0 if crawl_id else Process.cleanup_orphaned_workers(),
        "plugin_processes_orphaned": 0,
        "crawls_queued_without_retry_at": 0,
        "snapshots_queued_without_retry_at": 0,
        "snapshots_sealed_with_extension_uploads_only": 0,
        "snapshots_started_without_running_results": 0,
        "crawls_started_with_due_snapshots": 0,
        "crawls_started_waiting_on_future_snapshots": 0,
        "crawls_started_without_active_snapshots": 0,
    }

    if include_plugins and not crawl_id:
        import json
        import subprocess
        from abx_dl.execution import iter_plugin_command
        from abx_dl.models import PluginEnv
        from archivebox.config.common import get_config
        from archivebox.config.constants import CONSTANTS
        from archivebox.plugins.discovery import get_plugin_catalog

        config = get_config().model_dump(mode="json")
        # Plugin recovery concerns live runtime processes. Archive trees can
        # live on remote storage and contain historical PID-shaped artifacts.
        paths = [str(config["TMP_DIR"])]
        env = PluginEnv(**config).to_env()
        catalog = get_plugin_catalog()
        for plugin in catalog:
            command = catalog.command(plugin, "recover")
            if command is None or not paths:
                continue
            try:
                lines = list(
                    iter_plugin_command(
                        command,
                        stdin=[json.dumps({"config": config, "paths": paths})],
                        env=env,
                        cwd=CONSTANTS.DATA_DIR,
                        timeout=30,
                    ),
                )
                result = json.loads(lines[0]) if len(lines) == 1 else None
                count = result.get("processes_orphaned") if isinstance(result, dict) else None
                if type(count) is not int or count < 0:
                    raise ValueError("Recovery command must return a nonnegative processes_orphaned count")
                cleaned["plugin_processes_orphaned"] += count
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                detail = getattr(error, "stderr", None)
                if isinstance(detail, bytes):
                    detail = detail.decode(errors="replace")
                logger.exception("Plugin %s recovery failed: %s", plugin, detail.strip() if detail else error)

    running_hook_processes = Process.objects.filter(
        archiveresult__snapshot_id=OuterRef("pk"),
        process_type=Process.TypeChoices.HOOK,
        status=Process.StatusChoices.RUNNING,
    )
    active_child_snapshots = Snapshot.objects.filter(crawl_id=OuterRef("pk"), status__in=Snapshot.OPEN_STATES)
    due_child_snapshots = active_child_snapshots.exclude(status=Snapshot.StatusChoices.PAUSED).filter(
        Q(retry_at__isnull=True) | Q(retry_at__lte=now),
    )
    next_future_child_retry = Subquery(
        active_child_snapshots.filter(retry_at__gt=now).order_by("retry_at").values("retry_at")[:1],
    )

    # Broken lock repair: QUEUED rows with retry_at=NULL are invisible to the
    # queue. Set only the scheduling field so the runner owns the next tick.
    # A completed collection can have huge Crawl payloads and no queued rows.
    # SQLite's all-one-status statistics favor a table scan once retry_at is
    # included. Check the covering status index before acquiring a write lock
    # and reading those payload pages; do not cache this across recovery passes.
    # The owner subquery needs the primary key, forcing SQLite to fetch the
    # large rows. Probe status alone and recheck ownership on every update.
    if Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED, **crawl_filter).exists():
        queued_crawls = crawls.filter(status=Crawl.StatusChoices.QUEUED, **crawl_filter)
        cleaned["crawls_queued_without_retry_at"] = queued_crawls.filter(retry_at__isnull=True).update(retry_at=now, modified_at=now)
    cleaned["snapshots_queued_without_retry_at"] = snapshots.filter(
        status=Snapshot.StatusChoices.QUEUED,
        retry_at__isnull=True,
        crawl__status__in=Crawl.RUNNABLE_STATES,
        **snapshot_filter,
    ).update(retry_at=now, modified_at=now)

    # Find rare uploads through hook_name's index before checking their parents;
    # a correlated upload probe otherwise visits every sealed snapshot.
    extension_upload_results = ArchiveResult.objects.filter(
        hook_name=Snapshot.BROWSER_EXTENSION_UPLOAD_HOOK_NAME,
    )
    server_results = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk")).exclude(
        hook_name=Snapshot.BROWSER_EXTENSION_UPLOAD_HOOK_NAME,
    )
    extension_only_snapshots = (
        snapshots.filter(
            id__in=extension_upload_results.values("snapshot_id"),
            status=Snapshot.StatusChoices.SEALED,
            crawl__status__in=[Crawl.StatusChoices.QUEUED, Crawl.StatusChoices.STARTED, Crawl.StatusChoices.SEALED],
            **snapshot_filter,
        )
        .annotate(
            has_server_result=Exists(server_results),
        )
        .filter(has_server_result=False)
    )
    # Older browser-extension uploads could win a race with runner startup:
    # their successful external rows made the fresh Snapshot look finished
    # before its configured server-hook workset was materialized. Reopen only
    # that exact, recognizable state so the normal runner adds the missing
    # server rows to the same Snapshot and preserves the uploaded outputs.
    crawls.filter(
        id__in=Subquery(extension_only_snapshots.values("crawl_id")),
        status=Crawl.StatusChoices.SEALED,
    ).update(status=Crawl.StatusChoices.QUEUED, retry_at=now, modified_at=now)
    cleaned["snapshots_sealed_with_extension_uploads_only"] = extension_only_snapshots.update(
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=now,
        modified_at=now,
    )
    # ArchiveResults belong to the live hook lifecycle. Do not infer outcomes
    # from interrupted processes or reconstruct old stdout here. A new run
    # overwrites its own result and files as it executes (abx-plugins contract).
    interrupted_snapshots = snapshots.filter(status=Snapshot.StatusChoices.STARTED, **snapshot_filter).annotate(
        has_running_process=Exists(running_hook_processes),
    )

    # A capture is never resumed: plugins overwrite their outputs in place, so
    # an interrupted Snapshot starts over as a fresh queued capture that reruns
    # every hook. Recovery only runs from the elected runner after Process
    # cleanup proved old owners gone, so the dead owner's lease is irrelevant:
    # one that expired before the restart leaves retry_at in the past, and
    # skipping those left captures STARTED (shown as running) for days.
    # Process history cannot identify whole-capture attempts: the same hook can
    # be retried interactively, and deployments can change timeout settings.
    # Keep recovery to scheduling; only the live capture lifecycle seals work.
    # Materialize first: no read cursor may stay open across these writes.
    restartable = list(
        interrupted_snapshots.filter(has_running_process=False, crawl__status__in=Crawl.RUNNABLE_STATES),
    )
    restarted_crawls = set()
    for snapshot in restartable:
        if snapshots.filter(pk=snapshot.pk, status=Snapshot.StatusChoices.STARTED, retry_at=snapshot.retry_at).update(
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
            modified_at=now,
        ):
            cleaned["snapshots_started_without_running_results"] += 1
            restarted_crawls.add(snapshot.crawl_id)

    # A departing runner may already have requeued the parent with the
    # interrupted child's lease. Local takeover needs both rows due together.
    crawls.filter(pk__in=restarted_crawls, status=Crawl.StatusChoices.QUEUED, retry_at__gt=now).update(retry_at=now, modified_at=now)

    # Paused/cancelled crawls own their children's next transition; only make
    # an orphaned lease due so the runner's pause/seal pass can apply it.
    cleaned["snapshots_started_without_running_results"] += Snapshot.objects.filter(
        id__in=interrupted_snapshots.filter(has_running_process=False)
        .exclude(crawl__status__in=Crawl.RUNNABLE_STATES)
        .filter(Q(retry_at__isnull=True) | Q(retry_at__gt=now))
        .values("id"),
    ).update(retry_at=now, modified_at=now)

    # A dead runner can leave a past, future or missing deadline. Requeue
    # every unowned STARTED parent, letting the runner seal completed work.
    if Crawl.objects.filter(status=Crawl.StatusChoices.STARTED, **crawl_filter).exists():
        started_crawls = crawls.filter(status=Crawl.StatusChoices.STARTED, **crawl_filter)
        requeue = {"status": Crawl.StatusChoices.QUEUED, "modified_at": now}
        due_started_crawls = started_crawls.annotate(has_due_child=Exists(due_child_snapshots)).filter(has_due_child=True)
        # Admission compares the newest due snapshot with unparsed crawls.
        # Stamping the parent with recovery time would put old work ahead of
        # every new submission when the runner chooses between those queues.
        newest_due = Subquery(due_child_snapshots.order_by("-retry_at").values("retry_at")[:1])
        cleaned["crawls_started_with_due_snapshots"] = due_started_crawls.update(retry_at=Coalesce(newest_due, Value(now)), **requeue)
        future_started_crawls = started_crawls.annotate(
            has_active_child=Exists(active_child_snapshots),
            has_due_child=Exists(due_child_snapshots),
            next_child_retry=next_future_child_retry,
        ).filter(has_active_child=True, has_due_child=False)
        cleaned["crawls_started_waiting_on_future_snapshots"] = future_started_crawls.update(
            retry_at=Coalesce("next_child_retry", Value(now)),
            **requeue,
        )
        finished_started_crawls = started_crawls.annotate(has_active_child=Exists(active_child_snapshots)).filter(
            has_active_child=False,
        )
        cleaned["crawls_started_without_active_snapshots"] = finished_started_crawls.update(retry_at=now, **requeue)

    repair_messages = {
        "processes_stale_running": (
            "Closing {count} interrupted process(es) "
            "(ArchiveBox may have been interrupted before it was able to record that they stopped; any affected work can now be retried)."
        ),
        "processes_orphaned_workers": (
            "Closing {count} interrupted extractor process(es) "
            "(ArchiveBox may have been interrupted before it was able to record their result; affected extractor results can now be retried)."
        ),
        "plugin_processes_orphaned": "Stopped {count} abandoned plugin process(es).",
        "crawls_queued_without_retry_at": (
            "Starting {count} Crawl(s) that were queued but never started "
            "(ArchiveBox may have been interrupted before it was able to begin archiving them)."
        ),
        "snapshots_queued_without_retry_at": (
            "Starting {count} Snapshot(s) that were queued but never started "
            "(ArchiveBox may have been interrupted before it was able to archive those URLs)."
        ),
        "snapshots_sealed_with_extension_uploads_only": (
            "Finishing {count} browser-extension Snapshot(s) that received uploaded files before server extractors started "
            "(uploaded and server-created results will remain together on the same Snapshot)."
        ),
        "snapshots_started_without_running_results": (
            "Recovering {count} Snapshot(s) that were interrupted before finishing "
            "(ArchiveBox may have been interrupted before it was able to finish archiving them; unfinished captures start over from scratch)."
        ),
        "crawls_started_with_due_snapshots": (
            "Resuming {count} Crawl(s) with pending URLs ready to archive "
            "(ArchiveBox may have been interrupted before it was able to archive the remaining URLs; pending URLs will continue)."
        ),
        "crawls_started_waiting_on_future_snapshots": (
            "Resuming {count} Crawl(s) with URLs waiting for a later retry "
            "(ArchiveBox may have been interrupted before it was able to retry delayed URLs; they will retry later)."
        ),
        "crawls_started_without_active_snapshots": (
            "Finalizing {count} Crawl(s) that finished URL processing but were not closed cleanly "
            "(ArchiveBox may have been interrupted before it was able to save the final crawl status; archived data is not changed)."
        ),
    }
    for key, message in repair_messages.items():
        if cleaned[key]:
            recovery_console.print(f"[yellow]⚠️ Repairing: {message.format(count=cleaned[key])}[/yellow]")

    return cleaned
