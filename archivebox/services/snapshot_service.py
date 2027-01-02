from __future__ import annotations

import asyncio
import logging
from types import MappingProxyType
from .archive_result_service import ArchiveResultSavedEvent
from dataclasses import dataclass, field
from django_abx_plugins.selection import parse_plugin_selection
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from datetime import datetime
from functools import partial
from pathlib import Path

from asgiref.sync import sync_to_async
from django.utils import timezone
from abx_dl.events import (
    ArchiveResultEvent,
    ProcessCompletedEvent,
    SnapshotCleanupEvent,
    SnapshotCompletedEvent,
    SnapshotEvent,
)
from abx_dl.services.snapshot_service import SnapshotServices as DownloadSnapshotServices
from django_abxbus import LeasedProjection

if TYPE_CHECKING:
    from archivebox.config.common import ArchiveBoxBaseConfig
    from archivebox.core.models import Snapshot
    from archivebox.personas.models import Persona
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


def _owned_snapshot(snapshot_id: str, owned_retry_at, consumed_retry_plugins: list[str] | None):
    from archivebox.core.models import Snapshot

    # The same attempt owns cleanup whether it finished or the user pressed
    # cancel. Requeued, deleted and fully published captures have no such owner.
    snapshot = (
        Snapshot.objects.select_related("crawl", "crawl__created_by")
        .filter(id=snapshot_id, retry_at=owned_retry_at, status__in=(Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.SEALED))
        .exclude(status=Snapshot.StatusChoices.SEALED, retry_at=None)
        .first()
    )

    # Scheduling another plugin may preserve the deadline. Reject that
    # earlier attempt before it can close results or write diagnostics.
    if snapshot and sorted(snapshot.config.get("RETRY_PLUGINS", [])) == sorted(consumed_retry_plugins or []):
        return snapshot
    return None


def prepare_completed_snapshot(
    snapshot_id: str,
    *,
    owned_retry_at,
    consumed_retry_plugins: list[str] | None = None,
    error: str = "",
):
    from archivebox.core.models import Snapshot

    snapshot = _owned_snapshot(snapshot_id, owned_retry_at, consumed_retry_plugins)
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
    snapshot = _owned_snapshot(snapshot_id, owned_retry_at, consumed_retry_plugins)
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


def run_snapshot_maintenance(snapshot_id: str, *, output_dir: Path | None = None) -> bool:
    from archivebox.core.models import Snapshot
    from archivebox.config.constants import CONSTANTS

    snapshot = Snapshot.objects.select_related("crawl", "crawl__created_by").filter(id=snapshot_id).first()
    if snapshot is None:
        return False

    # A legacy bookmark can have a sealed parent without a capture. Keep
    # metadata migration independent of whether it is eligible for download.
    if snapshot.fs_migration_needed and snapshot.crawl.status == snapshot.crawl.StatusChoices.SEALED:
        snapshot.pause_if_unattempted()
    current_retry_at = snapshot.retry_at
    sealed = snapshot.status == Snapshot.StatusChoices.SEALED
    if sealed:
        snapshot.finalize_completed_upload_results()
    migrating = snapshot.fs_migration_needed
    if migrating:
        snapshot.migrate_filesystem_to_current_version()
    if sealed:
        # Both the foreground runner and worker_maintenance can settle a
        # sealed snapshot. Recheck the claim after filesystem work so an
        # intervening pause or new request wins. Older releases left explicit
        # plugin requests sealed. Only the capture runner may execute them.
        snapshot.refresh_from_db()
        if snapshot.status != Snapshot.StatusChoices.SEALED or snapshot.retry_at != current_retry_at:
            return True
        if plugins := snapshot.config.get("RETRY_PLUGINS"):
            return snapshot.schedule_plugin_run(plugins)
    if snapshot.is_paused:
        from archivebox.workers.models import RETRY_AT_MAX

        next_retry_at = RETRY_AT_MAX
    elif snapshot.status in Snapshot.OPEN_STATES:
        next_retry_at = timezone.now()
    else:
        next_retry_at = None
    updated = snapshot.safe_update(
        {"retry_at": next_retry_at},
        extra_filter={
            "status": snapshot.status,
            "retry_at": current_retry_at,
        },
    )
    # Release the maintenance claim even when the files are remote. Writing a new index
    # there would make an absent capture look like a complete local archive.
    if not updated or snapshot.fs_migration_needed:
        return False
    # The migration already carried the original manifest forward. Only
    # ordinary maintenance or an unindexed tree needs a new projection.
    if not migrating or not ((output_dir or snapshot.output_dir) / CONSTANTS.JSONL_INDEX_FILENAME).is_file():
        snapshot.write_index_jsonl(output_dir=output_dir)
    return True


@dataclass(kw_only=True)
class SnapshotPayload:
    snapshot: Snapshot
    runtime_persona: Persona
    base_config: ArchiveBoxBaseConfig
    catalog: PluginCatalog
    local_root: Path | None
    crawl_local_root: Path
    has_results: bool
    explicit_plugins: bool
    config: dict[str, Any] = field(init=False)
    output_dir: str = field(init=False)
    retry_at: datetime | None = None

    def __post_init__(self) -> None:
        # Resolve the path once while the joined crawl and owner are loaded.
        self.output_dir = str(self.snapshot.output_dir)

    def runtime_config(self, *, create_outputs: bool) -> dict[str, Any]:
        from django.conf import settings
        from archivebox.config.common import _plugin_enabled_config_keys, normalize_runtime_config

        snapshot, base_config = self.snapshot, self.base_config
        runtime_persona, persona = self.runtime_persona, snapshot.crawl.persona
        local_root, crawl_local_root = self.local_root, self.crawl_local_root
        # Persona copies and remote archive metadata must not occupy the one
        # thread used by unrelated result writes. Keep ORM reads above and
        # use this snapshot's materialized context, not mutable runner state.
        if create_outputs:
            # Restore the same inputs for every recapture. Each plugin
            # owns how it uses and overwrites its previous files.
            if "archive_remote" in settings.STORAGES and self.has_results:
                from archivebox.storage.backends import restore_snapshot
                from archivebox.storage.workers import prepare_rerun

                restore_snapshot(snapshot)
                # A selected plugin run cannot replace the whole capture's inventory.
                prepare_rerun(snapshot, overwrite=not self.explicit_plugins)
            snapshot.crawl.migrate_legacy_output_dir()
        runtime_overrides = {}
        if create_outputs and local_root is not None:
            from archivebox.personas.runtime import browser_profile_plugin
            from archivebox.plugins.discovery import get_plugin_special_config

            runtime_overrides.update(
                runtime_persona.prepare_runtime_for_snapshot(
                    snapshot,
                    browser_binary=get_plugin_special_config(browser_profile_plugin(), base_config)["binary"],
                    local_root=local_root,
                    use_template=persona is not None,
                ),
            )
            # The browser identifies the isolated profile by its canonical
            # directory. TMP_DIR may be a symlink (e.g. /tmp on macOS).
            runtime_overrides["PERSONAS_DIR"] = str(Path(runtime_overrides["PERSONAS_DIR"]).resolve())
        else:
            if create_outputs:
                runtime_persona.runtime_downloads_dir_for_crawl(snapshot.crawl, crawl_root=crawl_local_root).mkdir(
                    parents=True,
                    exist_ok=True,
                )
            # A peer may only have the staged exports, with no persistent
            # template files. Use the same copy throughout the crawl.
            runtime_overrides.update(runtime_persona.runtime_config(crawl_local_root))
        if create_outputs:
            Path(self.output_dir).mkdir(parents=True, exist_ok=True)
        config = base_config.for_crawl_runtime(
            crawl=snapshot.crawl,
            snapshot=snapshot,
            persona=persona,
            runtime_overrides=runtime_overrides,
            extra_context={
                "snapshot_id": str(snapshot.id),
            },
        )
        normalized_config = normalize_runtime_config(config)
        configured_plugins = parse_plugin_selection(normalized_config.get("PLUGINS"))
        selected_plugin_names = set(self.catalog.select(configured_plugins)) if configured_plugins is not None else None
        if selected_plugin_names is not None:
            for plugin_name, enabled_key in _plugin_enabled_config_keys().items():
                normalized_config.setdefault(enabled_key, plugin_name in selected_plugin_names)
        return normalized_config

    def prepare(self) -> SnapshotPayload:
        from django.db import close_old_connections
        from archivebox.core.share_review import record_persona_cookies

        # A queued snapshot may have become private since admission. Only
        # persisted permissions may authorize disclosure at execution time.
        close_old_connections()
        try:
            self.snapshot.refresh_from_db(fields=["permissions", "config"])
            record_persona_cookies(self.snapshot)
            self.config = self.runtime_config(create_outputs=True)
            return self
        finally:
            close_old_connections()

    def eligible(self) -> bool:
        from django.core.exceptions import ValidationError
        from archivebox.core.models import Snapshot

        row = self.snapshot
        if row.status in (Snapshot.DELETING_STATE, Snapshot.StatusChoices.PAUSED):
            return False
        try:
            row.validate_url_for_archiving()
        except ValidationError as err:
            if row.status != Snapshot.StatusChoices.SEALED:
                row.seal()
            logging.getLogger(__name__).warning("Refusing to archive invalid Snapshot URL %r: %s", row.url, err)
            return False
        if row.status == Snapshot.StatusChoices.SEALED:
            run_snapshot_maintenance(str(row.pk))
            return False
        # Old queues may predate discovery filters (e.g. YouTube player
        # probes). Respect frozen overrides and never suppress an explicit
        # seed or a re-capture. A skipped URL has no downloaded_at.
        if (
            row.depth
            and not row.downloaded_at
            and not row.crawl.url_passes_filters(
                row.url,
                depth=row.depth,
                snapshot=row,
                use_effective_config=False,
            )
        ):
            row.seal()
            return False
        # All remaining URLs share the crawl budget, including explicitly
        # submitted roots. abx-dl only enforces the current snapshot's size.
        limit_stop_reason = row.crawl.limit_stop_reason(
            config=self.config,
            verify_output_size=True,
            check_url_limit=False,
        )
        if limit_stop_reason in ("crawl_max_size", "crawl_timeout"):
            row.crawl.pause_for_limit(unstarted=row)
            return False
        return True

    def execution_config(self, plugins: PluginCatalog) -> dict[str, Any]:
        from archivebox.config.common import _environment_config, normalize_runtime_config
        from archivebox.plugins.discovery import enable_requested_plugins, snapshot_permissions

        config = normalize_runtime_config(self.config)
        config["ABX_RUNTIME"] = "archivebox"
        if self.explicit_plugins:
            enable_requested_plugins(config, plugins)
        # An explicit retry can enable a plugin but cannot make a private
        # snapshot public. Check both the stored and effective permissions.
        permissions = {self.snapshot.permissions, self.base_config.PERMISSIONS}
        if "PERMISSIONS" not in _environment_config():
            config["PERMISSIONS"] = self.snapshot.permissions
        for key, allowed in snapshot_permissions().items():
            if not permissions.issubset(allowed):
                config[key] = False
        return config

    def selected_plugins(self, requested: list[str] | None, defaults: list[str] | None) -> list[str] | None:
        # An explicitly empty selection must not fall back to the crawl.
        config = self.snapshot.config or {}
        selected = parse_plugin_selection(self.base_config.PLUGINS) if config.get("PLUGINS") else None
        return next((value for value in (requested, config.get("RETRY_PLUGINS") or None, selected, defaults) if value is not None), None)


class SnapshotServices(DownloadSnapshotServices):
    async def start(self, event: SnapshotEvent) -> None:
        from django_supervisord_takeover.supervisord_util import is_postgres_disconnect

        # A disconnected database cannot confirm the lease. Propagate the
        # original exception to the scheduler before hooks or sealing start.
        if any(is_postgres_disconnect(result.error) for result in event.event_results.values()):
            return
        await super().start(event)


class SnapshotService(LeasedProjection[list[str], datetime]):
    LISTENS_TO = [
        SnapshotEvent,
        SnapshotCleanupEvent,
        SnapshotCompletedEvent,
        ArchiveResultEvent,
        ArchiveResultSavedEvent,
        ProcessCompletedEvent,
    ]
    EMITS = []

    def __init__(
        self,
        bus,
        *,
        crawl_id: str,
        catalog: PluginCatalog,
        profile=None,
        worker=None,
        config_overrides: dict[str, Any] | None = None,
        requested_plugins: list[str] | None = None,
    ):
        from archivebox.core.models import Snapshot

        self.crawl_id = crawl_id
        self.catalog = catalog
        self.config_overrides = config_overrides
        self.requested_plugins = requested_plugins
        self.profile = profile
        self.worker = worker
        self._cookie_lock = asyncio.Lock()
        self._prepared_webhook_snapshots: set[str] = set()
        self._payloads: dict[str, SnapshotPayload] = {}
        super().__init__(
            bus,
            Snapshot.objects.filter(status=Snapshot.StatusChoices.STARTED),
            lease_field="retry_at",
        )
        self.bus.on(SnapshotEvent, self.on_SnapshotEvent)
        self.bus.on(SnapshotCompletedEvent, self.on_SnapshotCompletedEvent)
        self.executions = SnapshotServices(bus)
        self.bus.on(ArchiveResultSavedEvent, self.on_ArchiveResultSavedEvent)
        self.bus.on(ArchiveResultEvent, self.on_ArchiveResultEvent)
        self.bus.on(ProcessCompletedEvent, self.on_ProcessCompletedEvent)
        self._known_outputs: dict[str, set[str]] = {}
        self._output_dirs: dict[str, dict] = {}
        self._previews = {}

    def listen(self) -> None:
        # Preparation observers must run before the executor. The cleanup
        # projection publishes files only after the executor stops recorders.
        self.executions.listen()
        self.bus.on(SnapshotCleanupEvent, self.on_SnapshotCleanupEvent)

    @property
    def previews(self):
        return MappingProxyType(self._previews)

    def interrupted(self) -> bool:
        return self.worker is not None and self.worker.execution_interrupted()

    def stopped(self, key: str) -> bool:
        return self.worker is not None and self.worker.stopped(key)

    async def on_ArchiveResultSavedEvent(self, event: ArchiveResultSavedEvent) -> None:
        owner = self.executions.active.get(event.snapshot_id)
        if not owner or not self.bus.event_is_child_of(event, owner.request):
            return
        if event.retry_at:
            self._payloads[event.snapshot_id].retry_at = event.retry_at
        elif preview := self._previews.get(event.snapshot_id):
            result = await self.find_ancestor(event, ArchiveResultEvent)
            if result:
                await preview.update(result)

    async def on_ArchiveResultEvent(self, event: ArchiveResultEvent) -> None:
        if event.snapshot_id in self._known_outputs:
            await self.record_output(event.snapshot_id, event)

    async def on_ProcessCompletedEvent(self, event: ProcessCompletedEvent) -> None:
        if owner := self.executions.for_output(event.output_dir):
            await self.record_output(owner.snapshot.id, event)

    async def load_snapshot_payload(self, snapshot_id: str, *, prepare: bool = True) -> SnapshotPayload:
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot

        def load_context() -> SnapshotPayload:
            snapshots = Snapshot.objects.select_related("crawl__created_by", "crawl__persona")
            snapshot = snapshots.get(id=snapshot_id, crawl_id=self.crawl_id)
            from archivebox.api.webhook_events import emit_event

            # Once per admission, before native config and Persona preparation.
            # Existing results mean this is a resume/maintenance pass, not a new
            # capture. The existing lifecycle owns admission; no event rows are stored.
            first = snapshot_id not in self._prepared_webhook_snapshots
            has_results = first and snapshot.archiveresult_set.exists()
            if first and not has_results:
                if snapshot.status in Snapshot.RUNNABLE_STATES:
                    emit_event(snapshot, "BEFORE_CAPTURE")
                    # A plain refresh drops the joined owner and persona. Path
                    # resolution would then query Django from a file worker.
                    snapshot.refresh_from_db(from_queryset=snapshots)
                self._prepared_webhook_snapshots.add(snapshot_id)
            from archivebox.personas.models import Persona
            from archivebox.personas.runtime import browser_isolation

            persona = snapshot.crawl.persona
            runtime_persona = persona or Persona(name="Default")
            base_config = get_config(crawl=snapshot.crawl, snapshot=snapshot, persona=persona, overrides=self.config_overrides)
            crawl_local_root = runtime_persona.local_runtime_root_for_crawl(snapshot.crawl)
            local_root = None
            if browser_isolation(base_config) == "snapshot":
                local_root = runtime_persona.runtime_root_for_snapshot(snapshot, crawl_root=crawl_local_root)
            return SnapshotPayload(
                snapshot=snapshot,
                runtime_persona=runtime_persona,
                base_config=base_config,
                catalog=self.catalog,
                local_root=local_root,
                crawl_local_root=crawl_local_root,
                has_results=has_results,
                explicit_plugins=self.requested_plugins is not None or bool(snapshot.config.get("RETRY_PLUGINS")),
            )

        # Serialize admission through the version check so a delayed sibling
        # cannot roll the shared jar back after a newer snapshot refreshed it.
        async with self._cookie_lock:
            payload = await sync_to_async(load_context, thread_sensitive=True)()
            persona = payload.snapshot.crawl.persona
            if self.profile and persona:
                await self.profile.refresh_cookies(persona, payload.crawl_local_root, payload.local_root is None)

        if prepare:
            return await asyncio.to_thread(payload.prepare)
        payload.config = await asyncio.to_thread(payload.runtime_config, create_outputs=False)
        return payload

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
            and not self.stopped(snapshot_id)
        ):
            from archivebox.storage.inventory import discover_hook_files

            await discover_hook_files(snapshot_id, event, known, self._output_dirs[snapshot_id])

    @asynccontextmanager
    async def capture(
        self,
        payload: SnapshotPayload,
        *,
        defaults: list[str] | None,
        derived: dict[str, Any],
        factory: Callable[..., DownloadSnapshotService],
    ) -> AsyncGenerator[SnapshotEvent | None]:
        from abx_dl.models import Snapshot
        from archivebox.plugins.discovery import snapshot_attempt_timeout

        selection = payload.selected_plugins(self.requested_plugins, defaults)
        catalog = self.catalog.select(selection) if selection is not None else self.catalog
        config = payload.execution_config(catalog)
        key = str(payload.snapshot.pk)
        output_dir = Path(payload.output_dir)
        if self.stopped(key) or self.interrupted():
            yield None
            return
        self._known_outputs[key] = set()
        self._output_dirs[key] = {}

        self._payloads[key] = payload
        try:
            async with self.executions.capture(
                parent=None,
                snapshot=Snapshot(id=key, url=payload.snapshot.url, depth=int(payload.snapshot.depth), crawl_id=self.crawl_id),
                output_dir=output_dir,
                catalog=catalog,
                config=config,
                derived=derived,
                timeout=snapshot_attempt_timeout(catalog, config),
                factory=factory,
                publish_config=False,
                defer_output_scan=True,
            ) as service:
                yield service.request
            completed = service.completion
            if completed is None or self.interrupted():
                return
            if not completed.error and config.get("HASHES_COLLECTION_DEDUP") is True:
                from archivebox.core.collection_dedupe import deduplicate_sealed

                await asyncio.to_thread(deduplicate_sealed, key)
        finally:
            if preview := self._previews.pop(key, None):
                preview.close()
            del self._known_outputs[key], self._output_dirs[key], self._payloads[key]

    async def on_SnapshotEvent(self, event: SnapshotEvent) -> None:
        from archivebox.core.models import Snapshot

        snapshot = await Snapshot.objects.filter(id=event.snapshot_id, crawl_id=self.crawl_id).afirst()

        # A user edit between reservation and dispatch can revoke admission.
        # The same stop signal also releases a queued slot in the algorithm.
        if snapshot is None or snapshot.is_paused or self.stopped(event.snapshot_id) or self.interrupted():
            event._force_stop_signal.set()
            return
        if snapshot.status == Snapshot.StatusChoices.QUEUED:
            await sync_to_async(snapshot.advance_lifecycle, thread_sensitive=True)()
            await sync_to_async(snapshot.refresh_from_db, thread_sensitive=True)()
        if snapshot.status != Snapshot.StatusChoices.STARTED:
            event._force_stop_signal.set()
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
        await self.begin(event.snapshot_id, event, snapshot.retry_at, retry_plugins)

        key = event.snapshot_id
        service = self.executions.active.get(key)
        if not service or self.stopped(key):
            return
        payload = self._payloads[key]
        from abx_dl.config import GlobalConfig, RuntimeConfig
        from abx_dl.orchestrator import publish_config_events
        from archivebox.services.snapshot_preview import SnapshotPreview

        # Re-read permissions after the lease is claimed. An external
        # change before execution can still veto sharing this URL.
        prepared = await asyncio.to_thread(payload.prepare)
        config = prepared.execution_config(service.catalog)
        service.config = RuntimeConfig(user=GlobalConfig(**config), derived=service.config.derived)
        # Publish only the post-claim config. Until shared setup finishes
        # its hooks still need the crawl config, even during early downloads.
        setup = self.worker.algorithm.setup if self.worker and self.worker.algorithm else None
        if setup is None or setup.done():
            await publish_config_events(self.bus, config, service.config.derived, parent=event)

        def publish_input():
            from django.db import close_old_connections

            try:
                row = prepared.snapshot
                row.refresh_from_db()
                row.reconcile_filesystem_links()
                row.write_index_jsonl(output_dir=service.output_dir)
            finally:
                close_old_connections()

        preview = self._previews[key] = SnapshotPreview(service)
        await preview.start(service)
        await asyncio.to_thread(publish_input)

    async def on_SnapshotCleanupEvent(self, event: SnapshotCleanupEvent) -> None:
        if not event.finalize_snapshot:
            return
        # Discovery and publication belong to cleanup. A failed write must
        # reach the producer before it emits the final completion event.
        snapshot_id = event.snapshot_id

        async def discover():
            if not self.stopped(snapshot_id):
                await aproject_discovered_snapshots(snapshot_id)

        await self.publish(
            snapshot_id,
            event,
            before=discover,
            prepare=lambda expiry, plugins: prepare_completed_snapshot(
                snapshot_id,
                owned_retry_at=expiry,
                consumed_retry_plugins=plugins,
                error=event.error,
            ),
            write=partial(self._publish_snapshot, snapshot_id),
        )

    def _publish_snapshot(self, snapshot_id: str, snapshot, retry_plugins: list[str]) -> datetime:
        service = self.executions.active.get(snapshot_id)
        cancelled = self.stopped(snapshot_id) or bool(service and service.abort_requested)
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

    async def on_SnapshotCompletedEvent(self, event: SnapshotCompletedEvent) -> None:
        # A takeover leaves the previous durable lease intact so the next
        # runner repeats the whole attempt. A user abort still seals its files.
        snapshot_id = event.snapshot_id
        lease = await self.finish(snapshot_id, event)
        if lease is None:
            return
        retry_at = payload.retry_at if (payload := self._payloads.get(snapshot_id)) else None
        await sync_to_async(finalize_completed_snapshot, thread_sensitive=True)(
            event.snapshot_id,
            owned_retry_at=lease.expires_at,
            consumed_retry_plugins=lease.state,
            retry_at=None if self.stopped(snapshot_id) else retry_at,
            published_modified_at=lease.published,
            error=event.error,
        )
