from __future__ import annotations

import asyncio
import inspect
import os
import sys
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID
from weakref import WeakValueDictionary

from asgiref.sync import sync_to_async
from django.utils import timezone

from abx_dl.events import ArchiveResultEvent, ProcessCompletedEvent, ProcessEvent, ProcessStartedEvent, SnapshotCleanupEvent, SnapshotEvent
from abx_dl.output_files import OutputManifest
from abx_dl.services.base import BaseService

from .process_service import parse_event_datetime, save_hook_event

if TYPE_CHECKING:
    from archivebox.core.models import Snapshot


def _perf_trace(label):
    def decorator(func):
        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args, **kwargs):
                if os.environ.get("ARCHIVEBOX_PERF_TRACE") != "1":
                    return await func(*args, **kwargs)
                started_at = time.perf_counter()
                try:
                    return await func(*args, **kwargs)
                finally:
                    elapsed_ms = (time.perf_counter() - started_at) * 1000
                    print(f"PERF_TRACE label={label} ms={elapsed_ms:.3f}", file=sys.stderr, flush=True)

            return async_wrapper

        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            if os.environ.get("ARCHIVEBOX_PERF_TRACE") != "1":
                return func(*args, **kwargs)
            started_at = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                elapsed_ms = (time.perf_counter() - started_at) * 1000
                print(f"PERF_TRACE label={label} ms={elapsed_ms:.3f}", file=sys.stderr, flush=True)

        return sync_wrapper

    return decorator


@contextmanager
def _perf_span(label: str):
    if os.environ.get("ARCHIVEBOX_PERF_TRACE") != "1":
        yield
        return
    started_at = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        print(f"PERF_TRACE label={label} ms={elapsed_ms:.3f}", file=sys.stderr, flush=True)


def _manifest_metadata(manifest: OutputManifest) -> tuple[dict[str, dict], int, str]:
    return manifest.as_mapping(), manifest.total_size, ",".join(manifest.mimetypes)


def _resolve_output_metadata(raw_output_files: Any) -> tuple[dict[str, dict], int, str]:
    # Persist the manifest emitted by abx-dl. An empty report must stay empty:
    # the plugin directory also contains other hooks' and earlier runs' files,
    # so scanning it here would invent outputs the hook did not report.
    return _manifest_metadata(OutputManifest.from_value(raw_output_files))


def _normalize_status(status: str) -> str:
    if status == "noresult":
        return "noresults"
    return status or "failed"


def _extract_snapshot_title(snapshot_output_dir: str, plugin: str, output_str: str, *, snapshot_url: str) -> str:
    from archivebox.core.models import Snapshot
    from archivebox.plugins.discovery import get_snapshot_role_names, read_plugin_output_text

    if plugin not in get_snapshot_role_names("title_source"):
        return ""
    value = read_plugin_output_text(plugin, Path(snapshot_output_dir), output_str)
    return Snapshot._normalize_title_candidate(value, snapshot_url=snapshot_url)


def _should_update_snapshot_title(current_title: str, next_title: str, *, snapshot_url: str) -> bool:
    current = (current_title or "").strip()
    if not current or current.lower() == "pending..." or current == snapshot_url:
        return True
    return len(next_title) > len(current)


def _with_hook_result(snapshots, plugin, hook_name):
    from django.db.models import Exists, FilteredRelation, Q, OuterRef

    from archivebox.storage.models import ArchiveResultFile
    from archivebox.api.webhook_events import hook_subscriptions
    from archivebox.core.models import ArchiveResult

    # The unique constraint on (snapshot, plugin, hook_name) makes this
    # a single optional row. EXISTS also checks for rules without duplicating
    # the result when several rules match. Recheck on each new event.
    return (
        snapshots.alias(
            hook_result=FilteredRelation(
                "archiveresult",
                condition=Q(archiveresult__plugin=plugin, archiveresult__hook_name=hook_name),
            ),
        )
        .select_related("hook_result")
        .annotate(
            hook_subscribed=Exists(hook_subscriptions(ArchiveResult)),
            hook_has_files=~Q(hook_result__legacy_output_files={})
            | Exists(ArchiveResultFile.objects.filter(archiveresult_id=OuterRef("hook_result__pk"))),
        )
    )


@_perf_trace("archivebox.ArchiveResultService._save_archiveresult_event_sync")
def _save_archiveresult_event_to_db(
    event: ArchiveResultEvent,
    process_started: ProcessStartedEvent | ProcessCompletedEvent | None,
    retries=None,
) -> Snapshot | None:
    """Project one ArchiveResultEvent with a single thread-sensitive ORM hop.

    Avoid a separate thread-sensitive handoff per query. Return the loaded
    snapshot for subsequent output reads outside the shared DB executor.
    """
    from django.db.models import F, Subquery

    from archivebox.config.common import resolve_delete_after_config_value
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process

    # Each hook needs the current retention policy and discovery depth. Reading
    # the entire crawl here sends the full seed list and config across the
    # network for every result, including hooks with no output.
    snapshots = (
        Snapshot.objects.filter(id=event.snapshot_id)
        .select_related("crawl__created_by")
        .only(
            "id",
            "url",
            "depth",
            "config",
            "fs_version",
            "timestamp",
            "created_at",
            "bookmarked_at",
            "crawl__max_depth",
            "crawl__created_by__username",
        )
        .annotate(crawl_delete_after=F("crawl__config__DELETE_AFTER"))
    )
    if process_started is not None and event.status != "cancelled":
        started_at = parse_event_datetime(process_started.start_ts)
        if started_at is None:
            raise ValueError("ProcessStartedEvent.start_ts is required")
        process_query = Process.objects.filter(
            pwd=process_started.output_dir,
            cmd=[process_started.hook_path, *process_started.hook_args],
            started_at=started_at,
        )
        if process_started.pid:
            process_query = process_query.filter(pid=process_started.pid)
        # This independent scalar lookup shares the Snapshot round trip. Keep
        # the attempt identity and leave an existing link alone on a miss.
        snapshots = snapshots.annotate(hook_process_id=Subquery(process_query.order_by("-modified_at").values("id")[:1]))
    # URL filtering can report a result without launching a process. It
    # needs the same hook identity and rule check as a spawned hook.
    if event.status != "cancelled":
        snapshots = _with_hook_result(snapshots, event.plugin, event.hook_name)
    with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.snapshot_lookup"):
        snapshot = snapshots.first()
    if snapshot is None:
        return

    if event.status == "cancelled":
        # User cancellation supplies no new capture outcome: preserve prior
        # final results and every saved byte. It does end the interrupted
        # attempt, however; retaining STARTED here would leave a running card
        # under a sealed snapshot after Ctrl+C -> skip/abort. Retry starts the
        # same row again through ProcessStarted, without a persisted pause.
        if process_started is not None:
            started_at = parse_event_datetime(process_started.start_ts)
            if started_at is None:
                raise ValueError("ProcessStartedEvent.start_ts is required")
            # Match the actual attempt, not just the plugin: a late cancellation
            # from an earlier hook must not stop its newer retry's projection.
            snapshot.archiveresult_set.filter(
                plugin=event.plugin,
                hook_name=event.hook_name,
                status=ArchiveResult.StatusChoices.STARTED,
                start_ts=started_at,
            ).update(
                status=ArchiveResult.StatusChoices.SKIPPED,
                end_ts=parse_event_datetime(event.end_ts) or timezone.now(),
                modified_at=timezone.now(),
            )
        return

    with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.resolve_output_metadata"):
        output_files, output_size, output_mimetypes = _resolve_output_metadata(event.output_files)

    process_id = getattr(snapshot, "hook_process_id", None)
    with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.prepare_defaults"):
        start_ts = parse_event_datetime(event.start_ts)
        end_ts = parse_event_datetime(event.end_ts) or timezone.now()
        defaults = {
            "status": _normalize_status(event.status),
            "output_str": event.output_str or event.error,
            "output_json": event.output_json,
            "output_files": output_files,
            "output_size": output_size,
            "output_mimetypes": output_mimetypes,
            "start_ts": start_ts or timezone.now(),
            "end_ts": end_ts,
            "notes": event.error or "",
        }
        if process_id is not None:
            defaults["process_id"] = process_id
        elif process_started is None and event.status == "skipped" and start_ts is not None and start_ts == end_ts:
            # abx-dl reports a URL filter decision at one instant without a
            # subprocess. On takeover the same hook row can still point to a
            # real process from the prior node. Keep that Process in history,
            # but don't attribute this decision to it. A lookup miss for a
            # spawned attempt still preserves its existing link.
            defaults["process_id"] = None

    with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.result_get_or_create"):
        result = getattr(snapshot, "hook_result", None)
        # Preserve Chrome's single retry across process and runner restarts.
        # The same failure can arrive twice (stdout and exit reconciliation).
        # The first stored deadline also identifies the subsequent attempt.
        hint = (event.output_json or {}).get("retry_at")
        if event.status == "failed" and isinstance(hint, str):
            deadline = parse_event_datetime(hint)
            if deadline and timezone.is_aware(deadline):
                defaults["retry_at"] = deadline
                if retries is not None and not (result and result.retry_at):
                    retries[str(event.snapshot_id)] = deadline
        elif result and result.retry_at:
            defaults["retry_at"] = None
        subscribed = snapshot.hook_subscribed
        created = False
        if result is None:
            result, created = ArchiveResult.create_by_hook(
                snapshot,
                event.plugin,
                event.hook_name,
                defaults=defaults,
                hook_subscribed=subscribed,
            )
            # An insert, including one lost to a peer, consumes this check.
            subscribed = None

    with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.diff_fields"):
        update_fields = []
        # This runner already loaded the Snapshot/Crawl for the event. Resolve
        # retention here without extra parent reads so new results do not wait
        # for the bounded legacy-repair sweep to traverse historical rows.
        result.snapshot = snapshot
        retention = resolve_delete_after_config_value(snapshot.config, {"DELETE_AFTER": snapshot.crawl_delete_after})
        if result.set_delete_at_from_config(retention):
            update_fields.append("delete_at")
        for field, value in defaults.items():
            # The insert already wrote its links atomically. Only a later
            # emission can supersede the files for this result.
            if field == "output_files" and (created or (not value and not snapshot.hook_has_files)):
                continue
            if field == "output_files" or result.__dict__[field] != value:
                setattr(result, field, value)
                update_fields.append(field)
    if update_fields:
        with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.result_update"):
            result.save(update_fields=[*update_fields, "modified_at"], hook_subscribed=subscribed)

    if result.status in (ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS):
        return snapshot
    return None


def _read_archiveresult_outputs(
    snapshot: Snapshot,
    event: ArchiveResultEvent,
    process_started: ProcessStartedEvent | ProcessCompletedEvent | None,
) -> tuple[str, bool]:
    # Discovery already rejects roots at max_depth. Do not stat every hook's
    # archive directory when this capture cannot admit any discovered children.
    can_discover = snapshot.depth < snapshot.crawl.max_depth
    from archivebox.plugins.discovery import get_snapshot_role_names

    if event.plugin not in get_snapshot_role_names("title_source") and not can_discover:
        return "", False
    plugin_dir = (
        Path(process_started.output_dir)
        if process_started is not None and process_started.output_dir
        else Path(snapshot.output_dir) / event.plugin
    )
    title_output_str = (event.output_str or event.error) if event.status == "succeeded" else ""
    title = _extract_snapshot_title(str(plugin_dir.parent), event.plugin, title_output_str, snapshot_url=snapshot.url)
    return title, can_discover and (plugin_dir / "urls.jsonl").exists()


def _save_snapshot_title(snapshot_id: str, next_title: str) -> None:
    from archivebox.core.models import Snapshot

    snapshot = Snapshot.objects.filter(pk=snapshot_id).first()
    if snapshot and _should_update_snapshot_title(snapshot.title or "", next_title, snapshot_url=snapshot.url):
        snapshot.title = next_title
        snapshot.save(update_fields=["title", "modified_at"])


def mark_archiveresult_started(event: ProcessStartedEvent, *, snapshot_id: str, process_id: str) -> None:
    """Project a running abx-dl hook after its OS process is persisted.

    This DB state records process execution; the scheduler separately waits for
    stdout readiness before advancing past a background hook. Neither boundary
    proves that an archive was produced. Final status comes from the owning
    hook's ArchiveResultEvent, including corrections after an abnormal exit.
    Rows are per snapshot/plugin/hook: a recorder's start hook cannot declare
    that its separate export hook succeeded.
    """
    from archivebox.core.models import ArchiveResult, Snapshot

    started_at = parse_event_datetime(event.start_ts)
    if started_at is None:
        raise ValueError("ProcessStartedEvent.start_ts is required")

    # Only the parent ID is needed. Keep the joined result intact: UPDATE
    # webhooks serialize every field when a retry replaces the process.
    snapshots = Snapshot.objects.filter(pk=snapshot_id).only("id")
    snapshot = _with_hook_result(snapshots, event.plugin_name, event.hook_name).first()
    if snapshot is None:
        return
    result = getattr(snapshot, "hook_result", None)
    subscribed = snapshot.hook_subscribed
    if result is None:
        result, created = ArchiveResult.create_by_hook(
            snapshot,
            event.plugin_name,
            event.hook_name,
            defaults={"status": ArchiveResult.StatusChoices.STARTED, "start_ts": started_at, "process_id": process_id},
            hook_subscribed=subscribed,
        )
        if created:
            return
        subscribed = None
    if result.start_ts is not None and started_at <= result.start_ts:
        return
    result.status = ArchiveResult.StatusChoices.STARTED
    result.start_ts = started_at
    result.end_ts = None
    result.process_id = UUID(process_id)
    result.save(update_fields=["status", "start_ts", "end_ts", "process_id", "modified_at"], hook_subscribed=subscribed)


def _save_filtered_results(events: list[ArchiveResultEvent]) -> None:
    from django.db.models import Exists, F
    from archivebox.api.webhook_events import hook_subscriptions
    from archivebox.config.common import resolve_delete_after_config_value
    from archivebox.core.models import ArchiveResult, Snapshot

    # URL filters are consecutive, empty results from one snapshot attempt.
    # Updates must retain the old row's identity and detach its prior Process.
    # Subscribers need each model save, including intermediate folder changes.
    previous = ArchiveResult.objects.filter(snapshot_id=events[0].snapshot_id, hook_name__in=[e.hook_name for e in events])
    snapshot = (
        Snapshot.objects.filter(pk=events[0].snapshot_id)
        .only("config")
        .annotate(prior=Exists(previous), subscribed=Exists(hook_subscriptions(ArchiveResult)), retention=F("crawl__config__DELETE_AFTER"))
        .first()
    )
    if snapshot is None:
        return
    if snapshot.prior or snapshot.subscribed:
        for event in events:
            _save_archiveresult_event_to_db(event, None)
        return

    retention = resolve_delete_after_config_value(snapshot.config, {"DELETE_AFTER": snapshot.retention})
    rows = []
    for event in events:
        timestamp = parse_event_datetime(event.start_ts)
        row = ArchiveResult(
            snapshot=snapshot,
            plugin=event.plugin,
            hook_name=event.hook_name,
            status=event.status,
            output_str=event.output_str,
            start_ts=timestamp,
            end_ts=timestamp,
        )
        row.set_delete_at_from_config(retention)
        rows.append(row)
    ArchiveResult.objects.bulk_create(rows)


class ArchiveResultService(BaseService):
    """Project abx-dl ArchiveResult facts into Django models."""

    LISTENS_TO = [ArchiveResultEvent, ProcessEvent, SnapshotCleanupEvent]
    EMITS = []

    def __init__(self, bus, *, retries=None):
        self.retries = retries
        # A crawl can project hundreds of thousands of hook results. Completed
        # keys must not retain one lock forever; holders and waiters keep their
        # local strong reference until projection ends, preserving serialization.
        self.previews = {}
        self._filtered: dict[str, list[ArchiveResultEvent]] = {}
        self._save_locks: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = WeakValueDictionary()
        super().__init__(bus)
        self.bus.on(ArchiveResultEvent, self.on_ArchiveResultEvent__save_to_db)
        self.bus.on(ProcessEvent, self.flush_filtered)
        self.bus.on(SnapshotCleanupEvent, self.flush_filtered)

    async def flush_filtered(self, event: ProcessEvent | SnapshotCleanupEvent) -> None:
        # Both boundaries are direct children of the owning SnapshotEvent.
        # An unrelated tab or late background writer cannot drain its batch.
        if not event.event_parent_id or not (events := self._filtered.pop(event.event_parent_id, None)):
            return
        write = asyncio.create_task(sync_to_async(_save_filtered_results)(events))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise

    @_perf_trace("archivebox.ArchiveResultService.on_ArchiveResultEvent__save_to_db")
    async def on_ArchiveResultEvent__save_to_db(self, event: ArchiveResultEvent) -> None:
        # Only abx-dl's declarative URL filter reports directly to SnapshotEvent.
        # A real hook returning noresults still owns a Process and live outputs.
        if event.status == "skipped" and event.start_ts and event.start_ts == event.end_ts and event.event_parent_id:
            parent = self.bus.event_history.get(event.event_parent_id)
            if isinstance(parent, SnapshotEvent) and parent.snapshot_id == event.snapshot_id:
                self._filtered.setdefault(event.event_parent_id, []).append(event)
                return
        with _perf_span("archivebox.ArchiveResultService.on_ArchiveResultEvent.find_process_started"):
            process_started = await self.bus.find(
                ProcessStartedEvent,
                past=True,
                future=False,
                where=lambda candidate: self.bus.event_is_child_of(event, candidate),
            )
            if process_started is None:
                # Preparation can fail before spawn. The completed event still
                # identifies its durable failed attempt, without inventing a PID.
                process_started = await self.bus.find(
                    ProcessCompletedEvent,
                    past=True,
                    future=False,
                    where=lambda candidate: self.bus.event_is_child_of(event, candidate),
                )

        key = (str(event.snapshot_id), event.plugin, event.hook_name)
        lock = self._save_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # Cancelling sync_to_async can discard work still queued behind another
            # Django write. Finish this hook's reported outcome under its lock
            # before propagating cancellation, or snapshot cleanup will see
            # STARTED and mark a completed capture as failed.
            write = asyncio.create_task(
                save_hook_event(_save_archiveresult_event_to_db, event, process_started, self.retries),
            )
            try:
                snapshot = await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
            if snapshot is None:
                return
            if preview := self.previews.get(event.snapshot_id):
                await preview.update(event)
            # Archive storage may block on remote reads. Keep title/URL discovery
            # outside Django's shared executor so one hook cannot prevent other
            # hooks from persisting their result before the event deadline.
            title, has_urls = await asyncio.to_thread(_read_archiveresult_outputs, snapshot, event, process_started)
            if title:
                await sync_to_async(_save_snapshot_title, thread_sensitive=True)(str(snapshot.id), title)
            if has_urls:
                from .snapshot_service import aproject_discovered_snapshots

                # Only this producer finished. Cleanup reconciles all final
                # manifests after background writers have stopped.
                await aproject_discovered_snapshots(str(snapshot.id), plugin=event.plugin)
