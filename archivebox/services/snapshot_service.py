from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from datetime import datetime
from pathlib import Path

from asgiref.sync import sync_to_async
from django.utils import timezone
from abx_dl.events import (
    ArchiveResultEvent,
    CrawlStartEvent,
    ProcessCompletedEvent,
    SnapshotCleanupEvent,
    SnapshotCompletedEvent,
    SnapshotEvent,
)
from abx_dl.services.snapshot_service import SnapshotServices
from abx_dl.services.base import BaseService

if TYPE_CHECKING:
    from abx_dl.catalog import PluginCatalog
    from abx_dl.services.snapshot_service import SnapshotService as DownloadSnapshotService


def _load_discovery_context(snapshot_id: str):
    from archivebox.config.common import get_config
    from archivebox.core.models import Snapshot

    snapshot = Snapshot.objects.select_related("crawl", "crawl__created_by", "crawl__persona").filter(id=snapshot_id).first()
    if snapshot is None or snapshot.status == Snapshot.DELETING_STATE:
        return None
    crawl = snapshot.crawl
    # Budget pauses let in-flight captures finish. Keep their final parser
    # output too, while an explicitly paused snapshot stays inactive.
    finishing = crawl.is_paused and snapshot.status == Snapshot.StatusChoices.STARTED
    if (crawl.status not in crawl.RUNNABLE_STATES and not finishing) or snapshot.depth >= crawl.max_depth:
        return None
    return snapshot, get_config(crawl=crawl, snapshot=snapshot)


def _read_discovery_outputs(context, *, plugin: str | None = None, records=None):
    from archivebox.plugins.hooks import collect_urls_from_plugins

    snapshot, effective_config = context
    discovery_plugins = {name.strip() for name in effective_config.CRAWL_DISCOVERY_PLUGINS.split(",") if name.strip()}
    if plugin is not None and discovery_plugins and plugin not in discovery_plugins:
        return []
    discovered_urls = records if records is not None else collect_urls_from_plugins(Path(snapshot.output_dir), plugin=plugin)
    if discovery_plugins:
        # Provenance comes from the containing plugin directory, independently
        # of fields supplied by archived JSONL records.
        discovered_urls = [record for record in discovered_urls if record["plugin"] in discovery_plugins]
    return discovered_urls


def _project_discovered_snapshots(context, discovered_urls) -> list:
    snapshot, _effective_config = context
    if not discovered_urls:
        return []
    # The last allowed capture can discover the entire next depth. Preserve
    # those URLs up to CRAWL_MAX_URLS. Admission and completion enforce the
    # time and byte budgets without discarding the parser's work.
    return snapshot.crawl.create_discovered_snapshots(snapshot, discovered_urls, depth=snapshot.depth + 1)


def project_discovered_snapshots(snapshot_id: str) -> list:
    """Persist parser output before the parent Snapshot can enter a final state."""
    context = _load_discovery_context(snapshot_id)
    return _project_discovered_snapshots(context, _read_discovery_outputs(context)) if context else []


async def aproject_discovered_snapshots(snapshot_id: str, *, plugin: str | None = None) -> list:
    # Reading all parser files can wait on FUSE. Materialize ORM relations first,
    # then release the shared Django executor until the records are ready to save.
    context = await sync_to_async(_load_discovery_context, thread_sensitive=True)(snapshot_id)
    if context is None:
        return []
    output = await asyncio.to_thread(_read_discovery_outputs, context, plugin=plugin)
    return await sync_to_async(_project_discovered_snapshots, thread_sensitive=True)(context, output)


def _owned_snapshot(snapshot_id: str, owned_retry_at):
    from archivebox.core.models import Snapshot

    # The same attempt owns cleanup whether it finished or the user pressed
    # cancel. Requeued, deleted and fully published captures have no such owner.
    return (
        Snapshot.objects.select_related("crawl", "crawl__created_by")
        .filter(id=snapshot_id, retry_at=owned_retry_at, status__in=(Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.SEALED))
        .exclude(status=Snapshot.StatusChoices.SEALED, retry_at=None)
        .first()
    )


def prepare_completed_snapshot(
    snapshot_id: str,
    *,
    owned_retry_at,
    error: str = "",
):
    from archivebox.core.models import Snapshot

    snapshot = _owned_snapshot(snapshot_id, owned_retry_at)
    if snapshot is None:
        return None

    _project_snapshot_error(snapshot, error)

    # A cancelled capture still needs a manifest before the lease is released.
    # Keep it out of the download counters and skip crawl-limit processing.
    if snapshot.status == Snapshot.StatusChoices.SEALED:
        return snapshot
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["downloaded_at", "modified_at"])

    stop_reason = _crawl_limit_stop_reason(snapshot.crawl)
    if snapshot.crawl_id and stop_reason in ("crawl_max_size", "crawl_timeout"):
        snapshot.crawl.pause_for_limit()

    # Materialize the intended final record while holding only the in-process
    # ownership lock. Archive IO happens after releasing it, so even a slow
    # mount cannot prevent the scheduler from renewing this attempt's lease.
    return snapshot


def _project_snapshot_error(snapshot, error: str) -> None:
    if not error:
        return
    from archivebox.core.models import ArchiveResult
    from django.db.models import Case, F, TextField, Value, When
    from django.db.models.functions import Concat

    # This is projection of the owner's terminal failure, not a scan that
    # guesses completion from rows. Preserve final results/partial output and
    # only end real attempts whose last projected state was still STARTED.
    snapshot.archiveresult_set.filter(status=ArchiveResult.StatusChoices.STARTED).update(
        status=ArchiveResult.StatusChoices.FAILED,
        end_ts=timezone.now(),
        notes=Case(
            When(notes="", then=Value(error)),
            When(notes=error, then=F("notes")),
            default=Concat(F("notes"), Value("\n"), Value(error)),
            output_field=TextField(),
        ),
        modified_at=timezone.now(),
    )
    if error not in snapshot.notes:
        snapshot.notes = f"{snapshot.notes}\n{error}".strip()
        snapshot.save(update_fields=["notes", "modified_at"])


def finalize_completed_snapshot(
    snapshot_id: str,
    *,
    owned_retry_at,
    consumed_retry_plugins: list[str] | None = None,
    retry_at: datetime | None = None,
    published_modified_at: datetime | None = None,
    error: str = "",
) -> None:
    snapshot = _owned_snapshot(snapshot_id, owned_retry_at)
    if snapshot is None:
        return
    # Completion means the attempt ended, including a handled failure. It is
    # never a claim that every extractor succeeded. No filesystem work belongs
    # after this boundary, and no shutdown/finally repair is needed to finish it.
    new_error = bool(error and error not in snapshot.notes)
    _project_snapshot_error(snapshot, error)
    # The canonical record was published before this terminal DB transition.
    # Reuse its date so a copied capture round-trips exactly; a new terminal
    # error instead changes the metadata and must receive its own timestamp.
    completed_modified_at = None if new_error else published_modified_at
    # A concurrent request can add plugins without changing the scheduled
    # time. Only seal the exact selection that finished.
    if sorted(snapshot.config.get("RETRY_PLUGINS", [])) != sorted(consumed_retry_plugins or []):
        return
    # Release the lease only at completion, after every writer has stopped.
    # A cancellation or user reschedule wins over an upstream retry.
    if (
        retry_at
        and not error
        and snapshot.status == snapshot.StatusChoices.STARTED
        and snapshot.crawl.status in snapshot.crawl.RUNNABLE_STATES
        and _crawl_limit_stop_reason(snapshot.crawl) not in ("crawl_max_size", "crawl_timeout")
    ):
        from archivebox.progressmonitor.collection import record_rate_limits

        updated = (
            type(snapshot)
            .objects.filter(pk=snapshot.pk, status=snapshot.status, retry_at=owned_retry_at, config=snapshot.config)
            .update(
                status=snapshot.StatusChoices.QUEUED,
                retry_at=retry_at,
                downloaded_at=None,
                modified_at=timezone.now(),
            )
        )
        if updated:
            record_rate_limits(snapshot.crawl_id, {snapshot.pk: retry_at.timestamp()}, retry_at)
        return
    snapshot.seal(modified_at=completed_modified_at)


def _crawl_limit_stop_reason(crawl) -> str:
    from archivebox.config.common import get_config

    return crawl.limit_stop_reason(config=get_config(crawl=crawl), verify_output_size=True, check_url_limit=False)


class SnapshotService(BaseService):
    LISTENS_TO = [SnapshotEvent, SnapshotCompletedEvent]
    EMITS = []

    def __init__(self, bus, *, crawl_id: str, interrupted: Callable[[], bool] | None = None):
        self.crawl_id = crawl_id
        self.interrupted = interrupted
        self._run_ownership: dict[str, tuple[str, object, list[str], datetime | None]] = {}
        self.retries: dict[str, datetime] = {}
        self._ownership_lock = asyncio.Lock()
        super().__init__(bus)
        self.bus.on(SnapshotEvent, self.on_SnapshotEvent)
        self.bus.on(SnapshotCompletedEvent, self.on_SnapshotCompletedEvent)
        self.stopping: set[str] = set()
        from archivebox.core.recovery_util import is_postgres_disconnect

        self.executions = SnapshotServices(
            bus,
            cleanup=self.on_SnapshotCleanupEvent,
            output=self.record_output,
            interrupted=interrupted,
            retryable=is_postgres_disconnect,
        )
        self._known_outputs: dict[str, set[str]] = {}
        self._output_dirs: dict[str, dict] = {}
        self.previews = {}

    async def record_output(self, snapshot_id: str, event: ArchiveResultEvent | ProcessCompletedEvent) -> None:
        known = self._known_outputs[snapshot_id]
        if isinstance(event, ArchiveResultEvent):
            # Readiness can precede exit. Expose declared paths without walking
            # the output directory while the producer is still writing.
            for output in event.output_files:
                known.add(output.path if getattr(output, "root_relative", False) else f"{event.plugin}/{output.path}")
        elif (
            event.hook_name.startswith("on_Snapshot")
            and event.pid
            and not event.cancelled
            and event.status != "skipped"
            and snapshot_id not in self.stopping
        ):
            from archivebox.storage.inventory import discover_hook_files

            await discover_hook_files(snapshot_id, event, known, self._output_dirs[snapshot_id])

    async def run(
        self,
        parent: CrawlStartEvent,
        payload: dict[str, Any],
        *,
        config: dict[str, Any],
        derived: dict[str, Any],
        configure: Callable[[dict[str, Any]], dict[str, Any]],
        catalog: PluginCatalog,
        factory: Callable[..., DownloadSnapshotService],
        timeout: float,
        publish_config: bool,
        abort_requested: Callable[[], Awaitable[bool]],
    ) -> bool:
        from abx_dl.config import GlobalConfig, RuntimeConfig
        from abx_dl.models import Snapshot
        from abx_dl.orchestrator import publish_config_events
        from archivebox.services.snapshot_preview import SnapshotPreview

        key = payload["id"]
        output_dir = Path(payload["output_dir"])
        self._known_outputs[key] = set()
        self._output_dirs[key] = {}

        async def abort():
            return key in self.stopping or await abort_requested()

        async def prepare(service: DownloadSnapshotService) -> None:
            if key in self.stopping:
                return
            # Re-read permissions after the lease is claimed. An external
            # change before execution can still veto sharing this URL.
            prepared = await asyncio.to_thread(payload["_prepare"])
            config.clear()
            config.update(configure(prepared))
            service.config = RuntimeConfig(user=GlobalConfig(**config), derived=derived)
            if publish_config:
                await publish_config_events(self.bus, config)

            def publish_input():
                from django.db import close_old_connections

                try:
                    row = prepared["_snapshot"]
                    row.refresh_from_db()
                    row.reconcile_filesystem_links()
                    row.write_index_jsonl(output_dir=output_dir)
                finally:
                    close_old_connections()

            preview = self.previews[key] = SnapshotPreview(service)
            await preview.start(service)
            await asyncio.to_thread(publish_input)

        try:
            completed = await self.executions.run(
                parent,
                snapshot=Snapshot(id=key, url=payload["url"], depth=int(payload["depth"]), crawl_id=self.crawl_id),
                output_dir=output_dir,
                catalog=catalog,
                config=config,
                derived=derived,
                timeout=timeout,
                factory=factory,
                prepare=prepare,
                publish_config=publish_config,
                abort_requested=abort,
                defer_output_scan=True,
                stopped=lambda: key in self.stopping,
            )
            if completed is None:
                return False
            if not completed.error and config.get("HASHES_COLLECTION_DEDUP") is True:
                from archivebox.core.collection_dedupe import deduplicate_sealed

                await asyncio.to_thread(deduplicate_sealed, key)
            return True
        finally:
            if preview := self.previews.pop(key, None):
                preview.close()
            del self._known_outputs[key], self._output_dirs[key]

    async def on_SnapshotEvent(self, event: SnapshotEvent) -> None:
        from archivebox.core.models import Snapshot

        snapshot = await Snapshot.objects.filter(id=event.snapshot_id, crawl_id=self.crawl_id).afirst()

        if snapshot is not None:
            if snapshot.is_paused:
                return
            if snapshot.status == Snapshot.StatusChoices.QUEUED:
                await sync_to_async(snapshot.advance_lifecycle, thread_sensitive=True)()
                await sync_to_async(snapshot.refresh_from_db, thread_sensitive=True)()
            if snapshot.status != Snapshot.StatusChoices.STARTED:
                return
            if owner := self.executions.active.get(event.snapshot_id):
                from archivebox.config.constants import CONSTANTS
                from archivebox.storage.inventory import manifest_files
                from archivebox.storage.models import File

                # On a retry, published files and unfinished hook reports can
                # both predate this attempt. Seed once, never per hook.
                known = self._known_outputs[event.snapshot_id]
                prefix = owner.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"

                # Deserializing old JSON reports can be expensive. Keep both
                # the database cursor and path resolution off the event loop.
                @sync_to_async
                def seed():
                    rows = File.objects.filter(snapshot_id=snapshot.pk, path__startswith=prefix).values_list("path", flat=True)
                    known.update(path[len(prefix) :] for path in rows.iterator())
                    reports = snapshot.archiveresult_set.exclude(output_files={}).values_list("pk", "plugin", "output_files")
                    for report in reports.iterator(chunk_size=16):
                        known.update(manifest_files([report]))

                await seed()
            retry_plugins = [str(name).strip() for name in (snapshot.config or {}).get("RETRY_PLUGINS", []) if str(name).strip()]
            async with self._ownership_lock:
                self._run_ownership[str(event.snapshot_id)] = (str(event.event_id), snapshot.retry_at, retry_plugins, None)

    async def on_SnapshotCleanupEvent(self, event: SnapshotCleanupEvent) -> None:
        if not event.finalize_snapshot or (self.interrupted is not None and self.interrupted()):
            return
        async with self._ownership_lock:
            ownership = self._run_ownership.get(str(event.snapshot_id))
        if ownership is None or ownership[0] != str(event.event_parent_id):
            return
        # Discovery/filesystem projection is inside the cleanup phase so any
        # failure reaches its abx-dl owner before the terminal fact is emitted.
        if event.snapshot_id not in self.stopping:
            await aproject_discovered_snapshots(event.snapshot_id)

        async with self._ownership_lock:
            # Renewal may have changed the lease while discovery read remote
            # files. Re-read our own current ownership under its existing lock;
            # a stale event may not fail a new owner's ArchiveResult rows.
            ownership = self._run_ownership.get(str(event.snapshot_id))
            if ownership is None or ownership[0] != str(event.event_parent_id) or (self.interrupted is not None and self.interrupted()):
                return
            _, owned_retry_at, retry_plugins, published_modified_at = ownership
            prepared = await sync_to_async(prepare_completed_snapshot, thread_sensitive=True)(
                event.snapshot_id,
                owned_retry_at=owned_retry_at,
                error=event.error,
            )
        if prepared is None:
            return

        def publish():
            from django.db import close_old_connections

            try:
                # Registered after abx-dl's cleanup consumer: producers have
                # stopped. Publish before the DB seal. A power loss here leaves
                # the entire attempt restartable; a handled IO failure reaches
                # the owner's terminal error through this cleanup consumer.
                snapshot = prepared
                service = self.executions.active.get(event.snapshot_id)
                cancelled = event.snapshot_id in self.stopping or bool(service and service.abort_requested)
                inventory = snapshot.finalize_output_metadata(cancelled=cancelled)
                snapshot.refresh_from_db()
                record = snapshot.to_json()
                record["status"] = snapshot.StatusChoices.SEALED
                if sorted((snapshot.config or {}).get("RETRY_PLUGINS", [])) == sorted(retry_plugins):
                    record["config"].pop("RETRY_PLUGINS", None)
                snapshot.write_index_jsonl(snapshot_record=record)
                # The index is the last file replaced by capture. Register it
                # here, outside the lease lock, before announcing completion.
                from archivebox.storage.inventory import register_local_snapshot

                register_local_snapshot(snapshot, inventory=inventory)
                return snapshot.modified_at
            finally:
                close_old_connections()

        published_modified_at = await asyncio.to_thread(publish)
        async with self._ownership_lock:
            ownership = self._run_ownership.get(str(event.snapshot_id))
            if ownership is not None and ownership[0] == str(event.event_parent_id):
                # Keep the receipt with this attempt, not on disk or in a new
                # lifecycle state. Renewal may have advanced the DB lease while
                # publication waited on storage; it must not change this date.
                self._run_ownership[str(event.snapshot_id)] = (*ownership[:3], published_modified_at)

    async def renew_lease(self, snapshot_id: str, lease_until) -> bool | None:
        from archivebox.core.models import Snapshot

        async with self._ownership_lock:
            ownership = self._run_ownership.get(str(snapshot_id))
            if ownership is None:
                return None
            event_id, owned_retry_at, retry_plugins, published_modified_at = ownership
            updated = await Snapshot.objects.filter(
                id=snapshot_id,
                status=Snapshot.StatusChoices.STARTED,
                retry_at=owned_retry_at,
            ).aupdate(retry_at=lease_until)
            # A lease heartbeat is execution bookkeeping, not changed capture
            # metadata. Advancing modified_at here would invalidate a canonical
            # record while its remote filesystem write was still in flight.
            if updated:
                self._run_ownership[str(snapshot_id)] = (event_id, lease_until, retry_plugins, published_modified_at)
            return bool(updated)

    async def on_SnapshotCompletedEvent(self, event: SnapshotCompletedEvent) -> None:
        snapshot_id = str(event.snapshot_id)
        async with self._ownership_lock:
            ownership = self._run_ownership.get(snapshot_id)
            if ownership is None or ownership[0] != str(event.event_parent_id):
                return
            self._run_ownership.pop(snapshot_id, None)
        # abx-dl also emits completion after abort cleanup, even before the
        # first hook. Explicit user aborts seal a point-in-time capture so later
        # work cannot silently mix observations taken days apart; reopening it
        # is a separate user action. Takeover only replaces its execution owner.
        # Consult the runner's synchronous signal state: an exiting owner cannot
        # rely on another bus event arriving before this completion projector runs.
        # Leave its durable lease so the next elected runner restarts the entire
        # attempt; there is no persisted hook-level resume state.
        if self.interrupted is not None and self.interrupted():
            return
        _, owned_retry_at, retry_plugins, published_modified_at = ownership
        retry_at = self.retries.pop(snapshot_id, None)
        await sync_to_async(finalize_completed_snapshot, thread_sensitive=True)(
            event.snapshot_id,
            owned_retry_at=owned_retry_at,
            consumed_retry_plugins=retry_plugins,
            retry_at=None if snapshot_id in self.stopping else retry_at,
            published_modified_at=published_modified_at,
            error=event.error,
        )
