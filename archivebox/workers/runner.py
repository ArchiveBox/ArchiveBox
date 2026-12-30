from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import shutil
import sys
from collections.abc import Callable, Sequence
from contextlib import ExitStack, asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from functools import partial
from django_model_workers.scheduler import (
    BackgroundJob,
    BackgroundService,
    ModelQueue,
    Periodic,
    Retention,
    Scheduler,
    dispatch,
    dispatch_schedules,
    run_pending,
    wait_for_db_change,
)
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, TextIO, TypedDict, Unpack, cast
from uuid import UUID

from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django_abxbus import db_context, is_external_task_cancelled, run_event_now, task_context
from django.db.models import OuterRef, Q, Subquery
from archivebox.crawls.base_algorithm import queue_policy
from django.utils import timezone
from abx_dl.catalog import PluginCatalog

# Idle schedulers need queue models, not capture services or event validators.
# Import those at the operation that uses them so server startup does not
# compete with HTTP workers to initialize an unused capture runtime.
if TYPE_CHECKING:
    from archivebox.crawls.models import Crawl
    from abxbus import BaseEvent
    from abxbus.event_bus import EventBus
    from abx_dl.cli import LiveBusUI
    from abx_dl.events import CrawlAbortEvent, CrawlStartEvent
    from archivebox.crawls.base_algorithm import BaseAlgorithm
    from archivebox.machine.models import NetworkInterface, Process

from django_model_workers.groups import AdmissionOptions, GroupRunner
from archivebox.workers.resource_admission import resource_admission

from archivebox.config.common import (
    RUNTIME_REPORTING_CONFIG_KEYS,
    ArchiveBoxBaseConfig,
    filter_crawl_env,
    normalize_runtime_config,
    _environment_config,
    _plugin_enabled_config_keys,
)
from django_queryset_pagination.models import PagedQuerySet
from archivebox.misc.db import collection_read_only, run_db_optimize, uses_crawl_claims
from archivebox.core.shutdown_util import foreground_shutdown_signals, raise_if_shutdown_requested
from archivebox.plugins.discovery import current_process_attributes, get_plugin_catalog, plugin_operation, register_plugin_eventbus
from archivebox.plugins.selection import parse_plugin_selection
from django_model_workers.queues import GroupQueue, reconcile_group
from django_compact_uuid import compact_uuid
from archivebox.config.constants import CONSTANTS
from django_model_workers.claims import after_lifecycle_locks, claim_lost
from archivebox.crawls.locks import crawl_lifecycle_lock, owned_crawl_ids


def _bus_name(prefix: str, identifier: str) -> str:
    normalized = "".join(ch if ch.isalnum() else "_" for ch in identifier)
    return f"{prefix}_{normalized}"


def _runner_short_id(identifier) -> str:
    return str(identifier).replace("-", "")[-8:]


def _runner_console_line(*, crawl=None, crawl_id=None, snapshot=None, status: str = "STARTED") -> None:
    crawl_id = crawl.id if crawl is not None else crawl_id
    prefix = f"[Crawl#{_runner_short_id(crawl_id)}]"
    if snapshot is not None:
        prefix += f" [Snapshot#{_runner_short_id(snapshot.id)}]"
        label = snapshot.url
    elif crawl is not None:
        label = (crawl.label or "").strip() or (crawl.urls or "").partition("\n")[0].strip() or str(crawl_id)
    else:
        label = str(crawl_id)
    logging.getLogger(__name__).info(
        "%s [%s] %s",
        prefix,
        status,
        " ".join(str(label).split()),
        extra={"crawl_id": str(crawl_id), "snapshot_id": str(snapshot.id) if snapshot is not None else None},
    )


def create_bus(*, config: ArchiveBoxBaseConfig | dict[str, Any] | None = None, **kwargs: Any) -> EventBus:
    """Create an ArchiveBox bus and register apps with resolved operation config.

    CrawlRunner defers registration until its asynchronous startup has resolved
    crawl state. Passing None creates that bus without registering apps yet.
    """
    from abx_dl.orchestrator import create_bus as create_abx_dl_bus

    bus = create_abx_dl_bus(**kwargs)
    if config is not None:
        register_plugin_eventbus(bus, normalize_runtime_config(config))
    return bus


def _count_selected_hooks(catalog: PluginCatalog, selected_plugins: list[str] | None) -> int:
    selected = catalog.select(selected_plugins) if selected_plugins is not None else catalog
    return sum(1 for plugin in selected.values() for hook in plugin.hooks if "CrawlSetup" in hook.name or "Snapshot" in hook.name)


def _stream_hook_stdout(line: str) -> bool:
    # CrawlRunner projects discovery from urls.jsonl, including plugin
    # provenance and depth checks. Replaying every link through the bus can
    # keep a finished parser busy for minutes. Intake uses its own service
    # and still needs Snapshot events. Keep diagnostics, tags and results.
    if not line.startswith("{"):
        return True
    try:
        return json.loads(line).get("type") != "Snapshot"
    except ValueError:
        return True


def _enable_requested_plugins(config: dict[str, Any], plugins: PluginCatalog) -> None:
    # An explicit retry must still respect a worker's disabled plugins.
    env = _environment_config()
    for plugin in plugins.values():
        if plugin.enabled_key not in env and plugin.enabled_key in plugin.config.properties:
            config[plugin.enabled_key] = True


def snapshot_attempt_timeout(plugins: PluginCatalog, config: dict[str, Any]) -> float:
    # The hard ceiling the runner gives one complete capture attempt.
    from abx_dl.orchestrator import compute_phase_timeout

    return compute_phase_timeout(plugins.hooks("Snapshot"), config) + 120.0


def ensure_background_runner() -> bool:
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.supervisord_util import RUNNER_WORKER, get_existing_supervisord_process, get_worker, start_worker

    supervisor = get_existing_supervisord_process()
    runner_worker = get_worker(supervisor, "worker_runner") if supervisor else None
    if isinstance(runner_worker, dict) and runner_worker.get("statename") in ("STARTING", "RUNNING"):
        return False
    if supervisor is not None:
        start_worker(supervisor, RUNNER_WORKER())
        return True

    machine = Machine.current()
    Process.cleanup_stale_running(machine=machine)
    running_orchestrators = Process.objects.filter(
        machine=machine,
        status=Process.StatusChoices.RUNNING,
        process_type=Process.TypeChoices.ORCHESTRATOR,
    )
    if any(proc.is_running for proc in running_orchestrators):
        return False

    return False


# Only the unscoped daemon shares admission. Each crawl keeps its own
# event loop, browser, persona, hook queues and renewable Process claim.
_daemon_slots: dict[str, int] = {}


def _spare_crawl_id():
    from archivebox.crawls.base_algorithm import preferred_crawl_id

    if not collection_read_only():
        return preferred_crawl_id(queue_policy().active(), spare=True)


def _run_spare_crawl(pk):
    queue_policy().run_spare(
        pk,
        lock=crawl_lifecycle_lock(str(pk), blocking=False, concurrent=True, capture=True),
        read_only=collection_read_only,
        task=partial(run_due_snapshot, lock_seconds=60, schedule_all_crawls=True, wait_for_resources=False),
        group=partial(run_due_crawl, lock_seconds=10, schedule_all_crawls=True, wait_for_resources=False),
    )


type StartProfile = Callable[[Callable[[ExitStack], None], ExitStack], None]


class CrawlOptions(TypedDict, total=False):
    snapshot_ids: Sequence[str | UUID] | None
    selected_plugins: list[str] | None
    process_discovered_snapshots_inline: bool
    show_progress: bool
    interactive_interrupts: bool
    config_overrides: dict[str, Any] | None
    schedule_all_crawls: bool
    wait_for_resources: bool
    claimed_snapshot: tuple[str, str, datetime] | None
    on_admission: Callable[[], None] | None


class CrawlRunner(GroupRunner["Crawl", str | UUID, ArchiveBoxBaseConfig | dict[str, Any], "BaseAlgorithm"]):
    logger = logging.getLogger(__name__)
    task_label = "Snapshot"
    error_message = "One or more snapshot tasks failed"
    is_external_task_cancelled = staticmethod(is_external_task_cancelled)

    thread_name = "archivebox-crawl"
    spare_group = staticmethod(_spare_crawl_id)
    run_spare = staticmethod(_run_spare_crawl)

    def __init__(self, crawl: Crawl, **options: Unpack[CrawlOptions]):
        from archivebox.services.binary_service import ArchiveBoxBinaryService
        from archivebox.services.archive_result_service import ArchiveResultService
        from abxpkg.binary_service import BinaryService
        from abx_dl.events import CrawlAbortEvent
        from archivebox.services.crawl_service import CrawlService
        from abx_dl.services.archive_result_service import ArchiveResultService as HookArchiveResultService
        from abx_dl.services.process_service import ProcessService as HookProcessService
        from archivebox.services.machine_service import MachineService
        from archivebox.services.process_service import ProcessService as PersistedProcessService
        from archivebox.services.snapshot_service import SnapshotService
        from archivebox.services.tag_service import TagService

        schedule_all_crawls = options.get("schedule_all_crawls", False)
        wait_for_resources = options.get("wait_for_resources", True)
        interactive_interrupts = options.get("interactive_interrupts", False)
        selected_plugins = options.get("selected_plugins")
        shared = schedule_all_crawls and not wait_for_resources and uses_crawl_claims()
        super().__init__(crawl, group_id=str(crawl.id), admission=resource_admission, slots=_daemon_slots if shared else None)
        self.catalog = get_plugin_catalog()
        self.algorithm: BaseAlgorithm | None = None
        self._profile_copy = None
        self.bus = create_bus(
            name=_bus_name("ArchiveBox", str(crawl.id)),
            total_timeout=3600.0,
        )
        # Flush consecutive URL filter decisions before the next process
        # starts, or before cleanup if the last hook was filtered.
        self.snapshot_service = SnapshotService(
            self.bus,
            crawl_id=str(crawl.id),
            interrupted=self.execution_interrupted,
        )
        self.results = ArchiveResultService(self.bus, retries=self.snapshot_service.retries, previews=self.snapshot_service.previews)
        self.process_service = HookProcessService(
            self.bus,
            emit_jsonl=False,
            interactive_tty=interactive_interrupts,
            env_filter=filter_crawl_env,
            interrupted_hook_prompt=self._prompt_in_foreground if interactive_interrupts else None,
        )
        self.process_service.stdout_filter = _stream_hook_stdout
        self.persisted_process_service = PersistedProcessService(self.bus, on_started=self.results.started)
        self.binary_process_service = ArchiveBoxBinaryService(self.bus, crawl=True)
        BinaryService(self.bus)
        TagService(self.bus)
        self.crawl_service = CrawlService(self.bus, crawl_id=str(crawl.id))
        self.machine_service = MachineService(self.bus)
        self.process_discovered_snapshots_inline = options.get("process_discovered_snapshots_inline", True)
        self.schedule_all_crawls = schedule_all_crawls
        # Requeueing on transient I/O pressure releases the claim between
        # siblings. Wait with the same owner and browser instead. Shutdown,
        # takeover, cancellation and lease loss still interrupt admission.
        self.requeue_on_pressure = (not wait_for_resources or schedule_all_crawls) and not uses_crawl_claims()
        self.on_admission = options.get("on_admission")
        self.claimed_snapshot = options.get("claimed_snapshot")
        self.admit_snapshot = None
        self.show_progress = options.get("show_progress", True)
        self.interactive_interrupts = interactive_interrupts
        self.bus.on(CrawlAbortEvent, self.on_CrawlAbortEvent)
        self.config_overrides = dict(options.get("config_overrides") or {})

        HookArchiveResultService(self.bus, emit_jsonl=False, catalog=self.catalog)
        self.requested_plugins = selected_plugins
        self.selected_plugins = selected_plugins
        self.initial_snapshot_ids = options.get("snapshot_ids")
        self._snapshot_events = self.snapshot_service.executions.events
        self.stopping = self.snapshot_service.stopping
        self.persona = None
        self._cookie_lock = asyncio.Lock()
        self._cookie_version = None
        self.runtime_persona = None
        self.base_config: ArchiveBoxBaseConfig | dict[str, Any] = {}
        self.derived_config: dict[str, Any] = {}
        self.primary_url = ""
        self.crawl_output_dir = ""
        self._live_stream: TextIO | None = None
        self._live_ui: LiveBusUI | None = None
        self._prepared_webhook_snapshots: set[str] = set()

    def execution_interrupted(self) -> bool:
        """Owner loss preserves work; handled stops retain the owner's terminal facts."""
        # A failed setup used to precede every snapshot. Early downloads do
        # not make those incomplete attempts eligible for sealing or upload.
        setup = self.algorithm.setup if self.algorithm is not None else None
        if setup and setup.done() and (setup.cancelled() or setup.exception() is not None):
            return True
        return super().execution_interrupted()

    async def on_CrawlAbortEvent(self, event: CrawlAbortEvent) -> None:
        # A handled resource failure still has a terminal fact to persist.
        self.request_abort(user=event.user_initiated, interrupted=not event.user_initiated and not event.error)
        if event.user_initiated:
            # Exit 130 alone cannot distinguish a user's abort from a worker
            # displaced by takeover. Tell the owning add command explicitly
            # so it exits instead of reclaiming and restarting this crawl.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                (sys.__stderr__ or sys.stderr).write("ARCHIVEBOX_CRAWL_ABORTED\n")
                (sys.__stderr__ or sys.stderr).flush()

    def _interrupt_hook(self) -> None:
        from abx_dl.events import CrawlPauseEvent

        def force():
            # Only terminate processes owned by this command.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            os.write((sys.__stderr__ or sys.stderr).fileno(), b"\n[!] Forcing aborted crawl to exit now.\n")
            self.process_service.force_kill_owned_processes()
            os._exit(130)

        def draining():
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            stream = self._live_stream if self._live_stream is not None and not self._live_stream.closed else (sys.__stderr__ or sys.stderr)
            os.write(stream.fileno(), b"\nAborting crawl - finishing shutdown... Ctrl+C again to force exit.\n")

        async def dispatch() -> None:
            # ArchiveBox transports terminal intent; abx-dl alone decides pause
            # versus abort. No local counter may compete with its controller.
            await self.bus.emit(CrawlPauseEvent()).now()

        self.interrupt(force=force, draining=draining, pause=dispatch)

    async def _prompt_in_foreground(self, hook_name: str) -> Literal["abort", "retry", "skip"]:
        from abx_dl.services.process_service import ProcessService as HookProcessService

        rendered = self._live_ui.show_interrupt_prompt(hook_name) if self._live_ui is not None else False
        if sys.stdin.isatty():
            # Direct run is itself the outer terminal owner. Keep its asyncio
            # loop alive so background completions render above the prompt. No
            # supervisor parent exists here to consume an IPC prompt request.
            choice = (
                await HookProcessService.read_interrupt_choice(
                    hook_name,
                    render=not rendered,
                    is_active=lambda: not self.signal_abort_requested,
                    on_abort=lambda: setattr(self, "user_aborted", True),
                )
                or "abort"
            )
            if choice == "abort":
                # Also cover an inactive prompt that defaulted to abort. A
                # typed answer is recorded at the keypress by on_abort above.
                self.user_aborted = True
            return choice

        # A supervised worker has log pipes instead of terminal input. Its add
        # parent owns the same shared reader and returns the answer via signals.
        def prompt():
            stream = sys.__stderr__ or sys.stderr
            stream.write("ARCHIVEBOX_HOOK_INTERRUPTED " + json.dumps({"hook_name": hook_name, "rendered": rendered}) + "\n")
            stream.flush()

        return await self.interrupt_choice(prompt)

    def _request_abort_from_signal(self, sig: signal.Signals) -> None:
        self.shutdown(sig, daemon=os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1")

    async def cancelled(self) -> bool:
        from archivebox.crawls.models import Crawl

        return await super().cancelled() or await Crawl.objects.filter(id=self.group.id, status=Crawl.StatusChoices.SEALED).aexists()

    async def admission_stopped(self, *, refresh_config: bool = False) -> bool:
        from archivebox.crawls.models import Crawl

        if self.signal_abort_requested or claim_lost():
            return True
        if await sync_to_async(collection_read_only)():
            return True
        # Pause only stops admission. Read it and cancellation from the same
        # row so a pause turning into a cancellation cannot slip between polls.
        if refresh_config:
            # Refill needs current config and persona, never the URL intake.
            await self.group.arefresh_from_db(fields=["status", "config", "persona"])
            crawl = self.group
        else:
            crawl = await Crawl.objects.only("status").aget(id=self.group.id)
        return crawl.is_paused or crawl.status == Crawl.StatusChoices.SEALED

    async def stop_requested_tasks(self) -> None:
        from archivebox.core.models import Snapshot

        active_ids = self.active_ids()
        if not active_ids:
            return
        # Only captures emit SnapshotEvent. Maintenance of sealed rows must continue.
        # A crawl pause also marks its children paused but only stops admission.
        # Stop an individual capture promptly when its parent is still running.
        stop_capture = Q(status=Snapshot.StatusChoices.SEALED) | Q(
            status=Snapshot.StatusChoices.PAUSED,
            crawl__status=self.group.StatusChoices.STARTED,
        )
        stop = Q(status=Snapshot.DELETING_STATE) | (Q(pk__in=list(self._snapshot_events)) & stop_capture)
        stopped = Snapshot.objects.filter(stop, pk__in=active_ids).values_list("pk", "status")
        async for snapshot_pk, status in stopped:
            snapshot_id = str(compact_uuid(snapshot_pk))
            if not self.stop_task(snapshot_id):
                continue
            if (snapshot_event := self._snapshot_events.get(snapshot_id)) is not None:
                if status == Snapshot.StatusChoices.PAUSED:
                    await self.process_service.pause_snapshot_hooks(snapshot_event)
                else:
                    self.process_service.force_stop_snapshot(snapshot_event)

    async def watch_for_cancelled_crawl(self, parent_event: BaseEvent, *, poll_interval: float = 1.0) -> None:
        from abx_dl.events import CrawlAbortEvent

        async def cancel():
            event = self.bus.emit(CrawlAbortEvent(user_initiated=False, event_parent_id=parent_event.event_id))
            await run_event_now(event, event.event_timeout)

        seen_rules = set()

        async def check(active_ids):
            from archivebox.api.snapshot_rules import tick

            await sync_to_async(tick)(seen_rules, active_ids=active_ids)

        await self.watch(
            cancel,
            poll_interval=poll_interval,
            check=check if self.schedule_all_crawls and os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1" else None,
            error_message="Could not check active snapshot rules",
        )

    async def load(self) -> list[str]:
        loop = asyncio.get_running_loop()

        def start_profile(copy: Callable[[ExitStack], None], lock: ExitStack) -> None:
            self._profile_copy = asyncio.run_coroutine_threadsafe(asyncio.to_thread(copy, lock), loop)

        # DNS checks for a seed list and persona preparation can take
        # seconds. Sharing Django's default executor here strands other
        # crawls' hook completions before they even reach the database.
        async with db_context():
            snapshot_ids = await sync_to_async(self.load_run_state, thread_sensitive=True)(start_profile=start_profile)
        register_plugin_eventbus(self.bus, normalize_runtime_config(self.base_config))
        return snapshot_ids

    def progress(self):
        self._live_ui = self._create_live_ui()
        return self._live_ui

    async def execute(self, snapshot_ids: list[str]) -> None:
        if snapshot_ids:
            await self.run_crawl(snapshot_ids[0], snapshot_ids)

    async def flush(self):
        await self.bus.wait_until_idle(timeout=1.0 if self.skip_wait_until_idle else 30.0)
        await self.binary_process_service.flush_missing_finalizers()

    async def close_progress(self) -> None:
        if self._live_stream is not None:
            try:
                self._live_stream.close()
            except Exception:
                pass
            self._live_stream = None

    async def wait_for_profile(self) -> None:
        if self._profile_copy is not None:
            # Setup may never have started if ownership changed.
            # Never remove the runtime underneath the copy process.
            await asyncio.wait([asyncio.wrap_future(self._profile_copy)])

    async def project_binaries(self) -> None:
        from archivebox.services.binary_service import project_abxpkg_derived_cache_to_db

        # The library is shared across crawls. Discovering its
        # binaries must not hold up operations on this crawl.
        # Startup can fail before config is loaded. Preserve that exception.
        if not self.base_config:
            return
        lib_dir = self.base_config["ABXPKG_LIB_DIR"]
        archive_dir = CONSTANTS.ARCHIVE_DIR.resolve()
        overlaps_archive = lib_dir.is_relative_to(archive_dir) or archive_dir.is_relative_to(lib_dir)
        projection = partial(project_abxpkg_derived_cache_to_db, lib_dir)
        async with db_context():
            if overlaps_archive or not after_lifecycle_locks(projection):
                await sync_to_async(projection, thread_sensitive=True)()

    async def release_persona(self) -> None:
        if self.runtime_persona:
            async with db_context():
                await sync_to_async(self.runtime_persona.cleanup_runtime_for_crawl)(self.group)

    async def run(self) -> None:
        # Do not raise KeyboardInterrupt directly from an OS signal while
        # the asyncio loop is active. Python can inject it into whichever
        # task is currently running, which produces noisy "Task exception
        # was never retrieved" logs from unrelated abxbus housekeeping
        # tasks. _request_abort_from_signal() cancels the runner task
        # cooperatively instead; repeated signals still hard-exit in the
        # shared foreground signal handler.
        # Keep signal ownership through bus destruction AND durable finalization.
        # Restoring the outer/default handler before those awaits leaves a real
        # race: a rapid second Ctrl+C can kill Python during teardown, producing
        # supervisor exit -1 / shell 255 instead of an acknowledged user abort.
        with foreground_shutdown_signals(
            first_signal_message="\n[🛑] Got {signal_name}, stopping crawl worker...\n",
            on_signal=self._request_abort_from_signal,
            interrupt_handlers=self.interrupt_handlers(self._interrupt_hook, interactive=self.interactive_interrupts),
            raise_on_first_signal=False,
        ):
            await self.run_services(
                load=self.load,
                execute=self.execute,
                progress=self.progress,
                stop=self.process_service.stop,
                flush=self.flush,
                close=partial(self.bus.destroy, clear=False),
                cleanup=(self.close_progress, self.wait_for_profile),
                release=(self.project_binaries, self.release_persona, db_context()(sync_to_async(self.crawl_service.release))),
                on_admission=self.on_admission,
                claimed=self.claimed_snapshot,
            )

    def defer(self, **options: Unpack[AdmissionOptions]) -> bool:
        from archivebox.core.models import Snapshot

        return self.admission.defer(
            self.group,
            self.group.snapshot_set,
            runnable=Snapshot.RUNNABLE_STATES,
            minimum_free=lambda: int(self.configuration()["MEMORY_MIN_FREE"]),
            logger=self.logger,
            message="Capture admission deferred for crawl %s: %s",
            **options,
        )

    async def enqueue(self, snapshot_id: str | UUID, crawl_start_event: CrawlStartEvent | None = None) -> None:
        # ORM queue reads return UUIDs; event records carry compact strings.
        # Use the shared UUID representation before task/lease lookup and the
        # preparation/cleanup guards, or later snapshots skip those projections.
        from abx_dl.events import CrawlStartEvent
        from abxbus.event_bus import get_current_event, in_handler_context

        snapshot_id = str(compact_uuid(snapshot_id))
        if not await self.admit_task():
            return
        current_event = crawl_start_event or get_current_event()
        if not isinstance(current_event, CrawlStartEvent) and in_handler_context():
            return
        await self.start_task(
            snapshot_id,
            lambda: (
                self.run_snapshot(snapshot_id, current_event)
                if isinstance(current_event, CrawlStartEvent)
                else self.run_snapshot(snapshot_id)
            ),
            context=task_context(),
        )

    async def renew_group(self, until: datetime) -> None:
        from archivebox.crawls.models import Crawl

        await Crawl.objects.filter(id=self.group.id, status=Crawl.StatusChoices.STARTED).aupdate(retry_at=until, modified_at=timezone.now())

    async def renew_task(self, key: str, until: datetime) -> bool | None:
        return await self.snapshot_service.renew_lease(key, until)

    def limits(self, config: ArchiveBoxBaseConfig | dict[str, Any]) -> tuple[int, int, int]:
        assert self.algorithm is not None
        return int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]), int(config["MEMORY_MIN_FREE"]), self.algorithm.waiting_for_host

    def configuration(self):
        from archivebox.config.common import get_config

        return get_config(crawl=self.group, overrides=self.config_overrides)

    def higher_priority(self, active: list[str]) -> bool:
        return self.schedule_all_crawls and queue_policy().higher_priority(self.group_id, active)

    def pending(self, active_snapshot_ids: Sequence[str | UUID], slots: int) -> list[str | UUID]:
        from archivebox.core.models import Snapshot

        snapshots = self.group.snapshot_set
        pending = (
            snapshots.filter(status__in=Snapshot.RUNNABLE_STATES, retry_at__lte=timezone.now())
            .exclude(id__in=active_snapshot_ids)
            .order_by("depth", "created_at", "pk")
        )
        if slots <= 0:
            return []
        # Admission reserves a site's next start. Apply it in algorithm order
        # so a limit on one site cannot serialize other sites behind a busy host.
        assert self.algorithm is not None
        busy = snapshots.filter(pk__in=active_snapshot_ids)
        if self.admit_snapshot:
            from archivebox.crawls.base_algorithm import ready_snapshots

            return ready_snapshots(pending, busy, self.algorithm, slots, self.admit_snapshot, self.group.pk)
        return [pk for pk, _ in self.algorithm.pending_snapshots(pending, busy, slots)]

    def can_refill(self) -> bool:
        from abx_dl.events import CrawlStartEvent
        from abxbus.event_bus import get_current_event

        return isinstance(get_current_event(), CrawlStartEvent)

    def load_run_state(self, *, start_profile: StartProfile | None = None) -> list[str]:
        from archivebox.config.common import get_config
        from archivebox.personas.models import Persona

        self.primary_url = self.crawl_service.prepare(self.group)
        machine, current_iface, current_process = self.machine_service.prepare()
        self.persona = self.group.resolve_persona()
        self.runtime_persona = self.persona or Persona(name="Default")
        self._cookie_version = (self.runtime_persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")
        self.base_config = get_config(crawl=self.group, overrides=self.config_overrides)
        # The merged user payload owns auth paths and binary selections. The
        # install phase publishes resolved binaries; stale machine paths must
        # not override explicit runtime settings before that phase runs.
        env = _environment_config()
        self.derived_config = self.machine_service.derived_config(machine, self.base_config, env)
        self.crawl_output_dir = self.crawl_service.prepare_output(self.group)
        snapshot_ids = self.select_snapshots(env)
        # Parse and deduplicate before copying browser state. An empty import
        # has no capture runtime to prepare; a large persona otherwise blocks
        # the collection scheduler just to be deleted during finalization.
        if snapshot_ids:
            services: tuple[Callable[[], None], ...] = (
                partial(self.prepare_algorithm, current_iface, start_profile),
                partial(self.machine_service.start_services, current_process, self.base_config, self.selected_plugins),
                partial(self.persisted_process_service.record_crawl_config, machine, self.persona, self.group),
                partial(self.prepare_persona, env),
            )
            for service in services:
                service()
        return snapshot_ids

    def prepare_algorithm(self, current_iface: NetworkInterface, start_profile: StartProfile | None) -> None:
        from archivebox.crawls.algorithm_urls_all_at_once import AlgorithmURLsAllAtOnce
        from archivebox.crawls.algorithm_urls_one_by_one import AlgorithmURLsOneByOne

        # The accepting machine may never run this crawl. Resolve its
        # frozen algorithm once, with the capturing worker's capacity.
        algorithms: dict[str, type[BaseAlgorithm]] = {
            "urls-one-by-one": AlgorithmURLsOneByOne,
            "urls-all-at-once": AlgorithmURLsAllAtOnce,
            "auto": AlgorithmURLsAllAtOnce,
        }
        from archivebox.crawls.base_algorithm import snapshot_admission

        self.admit_snapshot = snapshot_admission(self.base_config, current_iface)
        algorithm = algorithms[self.base_config["CRAWL_ALGORITHM"]]
        self.max_concurrent_tasks = resource_admission.task_limit(int(self.base_config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]))
        self.algorithm = algorithm(
            self.catalog.select(self.selected_plugins),
            self.group.max_depth,
            self.max_concurrent_tasks,
            self.base_config,
            start_profile,
        )
        stream_urls = self.algorithm.stream_urls
        self.process_service.stdout_filter = lambda line: stream_urls() or _stream_hook_stdout(line)

    def prepare_persona(self, env: dict[str, Any]) -> None:
        assert self.runtime_persona is not None and self.algorithm is not None and isinstance(self.base_config, ArchiveBoxBaseConfig)
        runtime = self.runtime_persona.prepare_runtime_for_crawl(
            self.group,
            chrome_binary=self.base_config["CHROME_BINARY"],
            use_template=self.persona is not None,
            start_profile=self.algorithm.start_profile,
        )
        # Persona staging happens after get_config. Do not restore saved
        # credentials over an explicit path (or an empty opt-out).
        # The Persona template directory and the staged Chrome profile
        # have different lifetimes. Only the staged paths belong to hooks.
        settings_keys = env.keys() - type(self.base_config).runtime_derived_config_keys()
        self.base_config.update({key: value for key, value in runtime.items() if key not in settings_keys})

    def select_snapshots(self, env: dict[str, Any]) -> list[str]:
        from archivebox.core.models import Snapshot
        from archivebox.plugins.discovery import get_enabled_plugins

        if self.selected_plugins is None:
            configured_plugins = parse_plugin_selection(self.base_config.get("PLUGINS"))
            if configured_plugins is not None:
                self.selected_plugins = configured_plugins
            else:
                enabled_plugins = get_enabled_plugins(config=self.base_config)
                runtime_events = ("CrawlSetup", "CrawlCleanup", "Snapshot", "SnapshotCleanup")
                runtime_plugins = {
                    plugin.name for event_name in runtime_events for plugin, _hook in self.catalog.hooks(event_name, names=enabled_plugins)
                }
                self.selected_plugins = sorted(runtime_plugins)
        if self.group.is_paused:
            return []
        # Plan shared services and CrawlSetup for the same selections the
        # snapshots will use. A queued request may need a different browser
        # or indexer than the original crawl, including after takeover.
        self.default_plugins = self.selected_plugins
        self.setup_plugins: set[str] = set()
        use_defaults = False
        if self.initial_snapshot_ids:
            snapshot_ids = [str(snapshot_id) for snapshot_id in self.initial_snapshot_ids]
            pending = (
                self.group.snapshot_set.filter(id__in=snapshot_ids) if self.requested_plugins is None else self.group.snapshot_set.none()
            )
        else:
            # Preserve breadth-first URL order within the selected crawl.
            snapshot_ids = []
            pending = self.group.snapshot_set.filter(status__in=Snapshot.RUNNABLE_STATES, retry_at__lte=timezone.now()).order_by(
                "depth",
                "created_at",
                "pk",
            )
        # get_config resolves these above saved snapshot settings. In that
        # case the crawl defaults already contain the worker's selection.
        overridden = "PLUGINS" in self.config_overrides or "PLUGINS" in env
        for snapshot_id, retry_plugins, plugins in pending.values_list("id", "config__RETRY_PLUGINS", "config__PLUGINS").iterator():
            if not self.initial_snapshot_ids:
                snapshot_ids.append(str(snapshot_id))
            if self.requested_plugins is not None:
                continue
            selection = retry_plugins or (None if overridden else parse_plugin_selection(plugins))
            if selection:
                self.setup_plugins.update(selection)
            else:
                use_defaults = True
        if self.setup_plugins:
            self.selected_plugins = sorted(self.setup_plugins.union(self.default_plugins if use_defaults else ()))
        if not snapshot_ids:
            if self.group.snapshot_set.exclude(status__in=[Snapshot.StatusChoices.SEALED, Snapshot.StatusChoices.PAUSED]).exists():
                return []
            created = self.create_initial_snapshots()
            snapshots = created or list(self.group.snapshot_set.filter(depth__in=[0, 1]).order_by("depth", "created_at", "pk"))
            snapshot_ids = [str(snapshot.id) for snapshot in snapshots]
        return snapshot_ids

    def create_initial_snapshots(self) -> list:
        from abx_dl.orchestrator import parse_input

        if self.group.snapshot_set.exists():
            return []

        # Plain URL lists need no parser subprocess. Every other submitted
        # document is parsed by abx-dl and returned as discovery facts; only
        # those facts cross the ArchiveBox persistence boundary.
        parser_name = str(self.base_config.get("PARSER") or "auto").strip().lower()
        direct_urls = self.group.direct_urls(parser_name)
        if direct_urls:
            return self.group.create_discovered_snapshots(
                None,
                ({"url": url} for url in direct_urls),
                depth=0,
            )

        parser_catalog = self.catalog
        if parser_name not in {"auto", "url_list"}:
            parser_name = {"json": "jsonl", "atom": "rss", "csv": "txt", "tsv": "txt"}.get(parser_name, parser_name)
            requested = parser_name if parser_name.startswith("parse_") else f"parse_{parser_name}_urls"
            parser_catalog = self.catalog.select([requested])
        assert isinstance(self.base_config, ArchiveBoxBaseConfig)
        runtime_config = self.base_config.for_crawl_runtime(
            crawl=self.group,
            persona=self.persona,
            crawl_output_dir=self.group.output_dir,
        )
        if parser_name not in {"auto", "url_list"}:
            # PARSER selects input interpretation independently of the capture
            # PLUGINS selector, which may have disabled every parser hook.
            _enable_requested_plugins(runtime_config, parser_catalog)
        discovered = asyncio.run(
            parse_input(
                self.group.urls,
                parser_catalog,
                self.group.output_dir / "input",
                config=normalize_runtime_config(runtime_config),
                derived_config=normalize_runtime_config(self.derived_config),
                runtime="archivebox",
                auto_install=True,
                emit_jsonl=False,
                env_filter=filter_crawl_env,
            ),
        )
        records = [snapshot.model_dump(mode="json") for snapshot in discovered]
        created = self.group.create_discovered_snapshots(None, records, depth=0)
        if created:
            self.primary_url = created[0].url
        return created

    def _create_live_ui(self) -> LiveBusUI | None:
        from abx_dl.cli import LiveBusUI, ProgressConsole

        if not self.show_progress:
            return None
        stdout_is_tty = sys.stdout.isatty()
        stderr_is_tty = sys.stderr.isatty()
        interactive_tty = stdout_is_tty or stderr_is_tty
        stream = sys.stderr if stderr_is_tty or not stdout_is_tty else sys.stdout
        progress_tty = os.environ.get("ARCHIVEBOX_PROGRESS_TTY")
        if progress_tty or (interactive_tty and os.path.exists("/dev/tty")):
            try:
                self._live_stream = open(progress_tty or "/dev/tty", "w", buffering=1, encoding=stream.encoding or "utf-8")
                stream = self._live_stream
                interactive_tty = stream.isatty()
            except OSError:
                self._live_stream = None
        try:
            terminal_size = os.get_terminal_size(stream.fileno())
            terminal_width = terminal_size.columns
            terminal_height = terminal_size.lines
        except (AttributeError, OSError, ValueError):
            terminal_size = shutil.get_terminal_size(fallback=(160, 40))
            terminal_width = terminal_size.columns
            terminal_height = terminal_size.lines
        ui_console = ProgressConsole(
            file=stream,
            force_terminal=interactive_tty,
            width=terminal_width,
            height=terminal_height,
            _environ={
                "COLUMNS": str(terminal_width),
                "LINES": str(terminal_height),
            },
        )
        plugins_label = (
            f"all ({len(self.catalog)} available)" if self.selected_plugins is None else ", ".join(self.selected_plugins) or "none"
        )
        live_ui = LiveBusUI(
            self.bus,
            total_hooks=_count_selected_hooks(self.catalog, self.selected_plugins),
            timeout_seconds=self.base_config["TIMEOUT"],
            ui_console=ui_console,
            interactive_tty=interactive_tty,
        )
        live_ui.print_intro(
            url=self.primary_url or "crawl",
            output_dir=Path(self.crawl_output_dir),
            plugins_label=plugins_label,
        )
        return live_ui

    async def refresh_cookies(self, persona, root, shared_browser):
        from abx_dl.config import get_plugin_env
        from abx_dl.services.binary_service import build_plugin_process_env
        from archivebox.storage.inputs import refresh_cookies

        await asyncio.to_thread(refresh_cookies, persona, root)
        # Snapshot-isolated browsers import the new pair on launch.
        directory = Path(self.crawl_output_dir)
        if not shared_browser or self.base_config.get("CHROME_CDP_URL") or not (directory / "chrome/cdp_url.txt").is_file():
            return
        plugin = self.catalog["chrome"]
        runtime = await get_plugin_env(self.bus, plugin=plugin, run_output_dir=directory)
        env = await build_plugin_process_env(self.bus, catalog=self.catalog, plugin=plugin, runtime_env=runtime.to_env())
        script = Path(__file__).with_name("refresh_cookies.js")
        command = [env["NODE_BINARY"], script, plugin.path, directory / "chrome", root]
        await asyncio.to_thread(subprocess.run, command, env=env, check=True, timeout=runtime.TIMEOUT)

    async def load_snapshot_payload(self, snapshot_id: str, *, prepare: bool = True) -> dict[str, Any]:
        from django.conf import settings
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot

        def load_context():
            snapshots = Snapshot.objects.select_related("crawl__created_by", "crawl__persona")
            snapshot = snapshots.get(id=snapshot_id)
            from archivebox.api.webhook_events import emit_event

            # Once per admission, before native config and Persona preparation.
            # Existing results mean this is a resume/maintenance pass, not a new
            # capture. The existing lifecycle owns admission; no event rows are stored.
            first = snapshot_id not in self._prepared_webhook_snapshots
            has_results = first and snapshot.archiveresult_set.exists()
            if first and not has_results:
                if snapshot.status in Snapshot.RUNNABLE_STATES:
                    emit_event(snapshot, "BEFORE_QUEUE")
                    emit_event(snapshot, "BEFORE_CAPTURE")
                    # A plain refresh drops the joined owner and persona. Path
                    # resolution would then query Django from a file worker.
                    snapshot.refresh_from_db(from_queryset=snapshots)
                self._prepared_webhook_snapshots.add(snapshot_id)
            from archivebox.personas.models import Persona

            persona = snapshot.crawl.persona
            runtime_persona = persona or Persona(name="Default")
            base_config = get_config(crawl=snapshot.crawl, snapshot=snapshot, persona=persona, overrides=self.config_overrides)
            crawl_local_root = runtime_persona.local_runtime_root_for_crawl(snapshot.crawl)
            local_root = None
            if str(base_config.get("CHROME_ISOLATION") or "crawl").lower() == "snapshot":
                local_root = crawl_local_root.parent.parent / "snapshots" / str(snapshot.id) / ".persona" / runtime_persona.name
            return snapshot, persona, runtime_persona, base_config, snapshot.tags_str(), local_root, crawl_local_root, has_results

        # Serialize admission through the version check so a delayed sibling
        # cannot roll the shared jar back after a newer snapshot refreshed it.
        async with self._cookie_lock:
            context = await sync_to_async(load_context, thread_sensitive=True)()
            snapshot, persona, runtime_persona, base_config, tags, local_root, crawl_local_root, has_results = context
            version = (runtime_persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")
            if persona and persona == self.persona and version and version != self._cookie_version:
                await self.refresh_cookies(persona, crawl_local_root, local_root is None)
                self._cookie_version = version

        def prepare_payload(*, create_outputs: bool = True):
            # Persona copies and remote archive metadata must not occupy the one
            # thread used by unrelated result writes. Keep ORM reads above and
            # use this snapshot's materialized context, not mutable runner state.
            if create_outputs:
                # Restore the same inputs for every recapture. Each plugin
                # owns how it uses and overwrites its previous files.
                if "archive_remote" in settings.STORAGES and has_results:
                    from archivebox.storage.backends import restore_snapshot
                    from archivebox.storage.workers import prepare_rerun

                    restore_snapshot(snapshot)
                    # A selected plugin run cannot replace the whole capture's inventory.
                    prepare_rerun(snapshot, overwrite=self.requested_plugins is None and not snapshot.config.get("RETRY_PLUGINS"))
                snapshot.crawl.migrate_legacy_output_dir()
            runtime_chrome_overrides = {}
            if create_outputs and str(base_config.get("CHROME_ISOLATION") or "crawl").lower() == "snapshot":
                runtime_chrome_overrides.update(
                    runtime_persona.prepare_runtime_for_snapshot(
                        snapshot,
                        chrome_binary=base_config["CHROME_BINARY"],
                        local_root=local_root,
                        use_template=persona is not None,
                    ),
                )
                # Chrome identifies the isolated profile by its canonical
                # directory. TMP_DIR may be a symlink (e.g. /tmp on macOS).
                runtime_chrome_overrides["PERSONAS_DIR"] = str(Path(runtime_chrome_overrides["PERSONAS_DIR"]).resolve())
            else:
                crawl_downloads_dir = crawl_local_root / "chrome_downloads"
                if create_outputs:
                    crawl_downloads_dir.mkdir(parents=True, exist_ok=True)
                # A peer may only have the staged exports, with no persistent
                # template files. Use the same copy throughout the crawl.
                runtime_chrome_overrides.update(runtime_persona.runtime_config(crawl_local_root))
            snapshot_output_dir = str(snapshot.output_dir)
            if create_outputs:
                Path(snapshot_output_dir).mkdir(parents=True, exist_ok=True)
            config = base_config.for_crawl_runtime(
                crawl=snapshot.crawl,
                snapshot=snapshot,
                persona=persona,
                runtime_overrides=runtime_chrome_overrides,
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
            return {
                "id": str(snapshot.id),
                "url": snapshot.url,
                "title": snapshot.title,
                "timestamp": snapshot.timestamp,
                "bookmarked_at": snapshot.bookmarked_at.isoformat() if snapshot.bookmarked_at else "",
                "created_at": snapshot.created_at.isoformat() if snapshot.created_at else "",
                "tags": tags,
                "depth": snapshot.depth,
                "status": snapshot.status,
                "permissions": snapshot.permissions,
                "retry_at": snapshot.retry_at,
                "output_dir": snapshot_output_dir,
                "config": normalized_config,
                # Keep the crawl selection when the snapshot has none. For
                # an explicit selection, use the worker's resolved value.
                "selected_plugins": parse_plugin_selection(base_config.PLUGINS) if (snapshot.config or {}).get("PLUGINS") else None,
                "retry_plugins": list((snapshot.config or {}).get("RETRY_PLUGINS") or []),
                "_snapshot": snapshot,
            }

        def prepare_capture():
            from django.db import close_old_connections

            # Cache lookup and remote restoration run outside the ORM thread.
            # Pool threads can sit idle for a whole capture between uses.
            close_old_connections()
            try:
                # Re-read persisted privacy immediately before hook preparation.
                # Config defaults and overrides must never grant disclosure.
                snapshot.refresh_from_db(fields=["permissions"])
                return prepare_payload()
            finally:
                close_old_connections()

        if prepare:
            return await asyncio.to_thread(prepare_capture)
        payload = await asyncio.to_thread(prepare_payload, create_outputs=False)
        payload["_prepare"] = prepare_capture
        return payload

    async def run_crawl(self, root_snapshot_id: str, snapshot_ids: list[str]) -> None:
        from abx_dl.models import Snapshot as AbxSnapshot
        from abx_dl.orchestrator import run_crawl

        # The algorithm is chosen once when the crawl is loaded. Its callbacks
        # must use that same instance throughout setup and admission.
        algorithm = self.algorithm
        assert algorithm is not None
        # Startup already has one resource slot. Reserve its URL before
        # installing plugins or launching Chrome: a peer may have received
        # Retry-After for every remaining host on this network.
        first = []
        if self.initial_snapshot_ids is None and self.admit_snapshot:
            first = await sync_to_async(self.pending)([], 1)
            if not first:
                return
            root_snapshot_id = str(first[0])
        snapshot = await self.load_snapshot_payload(root_snapshot_id, prepare=False)
        config = normalize_runtime_config(snapshot["config"])
        derived_config = normalize_runtime_config(self.derived_config)
        output_dir = Path(self.crawl_output_dir)
        plugins = self.catalog.select(self.selected_plugins)
        if algorithm.parallel:
            await self.measure_initial_cost()
        config["ABX_RUNTIME"] = "archivebox"
        if self.requested_plugins is not None:
            _enable_requested_plugins(config, plugins)
        elif self.setup_plugins:
            _enable_requested_plugins(config, self.catalog.select(sorted(self.setup_plugins)))
        abx_snapshot = AbxSnapshot(
            id=snapshot["id"],
            url=snapshot["url"],
            depth=int(snapshot["depth"]),
            crawl_id=str(self.group.id),
        )

        async def prepare():
            if self._profile_copy is not None:
                await asyncio.shield(asyncio.wrap_future(self._profile_copy))

        async def run_snapshots(_event: CrawlStartEvent) -> None:
            await self.run_batch(snapshot_ids, self.base_config, explicit=self.initial_snapshot_ids is not None, first=first)

        await run_crawl(
            self.bus,
            snapshot=abx_snapshot,
            output_dir=output_dir,
            catalog=plugins,
            config=config,
            derived=derived_config,
            snapshot_timeout=snapshot_attempt_timeout(plugins, config),
            snapshot_count=int(config.get("CRAWL_MAX_URLS") or len(snapshot_ids) or 1),
            crawl_service=algorithm.crawl_service,
            run_snapshots=run_snapshots,
            abort_requested=self.abort_requested,
            services=partial(self.crawl_services, plugins),
            prepare=prepare,
        )
        if await self.cancelled():
            self.skip_wait_until_idle = True

    @asynccontextmanager
    async def crawl_services(self, plugins, crawl_event):
        from archivebox.misc.db import is_postgres
        from archivebox.progressmonitor.frames import serve_frames
        from archivebox.progressmonitor.metrics import publish_crawl_usage

        # Workers on other hosts cannot see this runner's temporary frames.
        # A preview is optional and must never hold up capture or shutdown.
        services = []
        if is_postgres() and "chrome_screencast" in plugins:
            assert isinstance(self.base_config, ArchiveBoxBaseConfig)
            services.append(serve_frames(self.group.pk, self.results.previews, self.base_config.TMP_DIR))
        services.append(publish_crawl_usage(self.group_id, self.persisted_process_service.running_hooks, self.base_config))
        async with self.services(*services, watcher=self.watch_for_cancelled_crawl(crawl_event)):
            yield

    async def run_snapshot(self, snapshot_id: str, crawl_start_event: CrawlStartEvent | None = None) -> None:
        from abx_dl.events import CrawlStartEvent
        from abxbus.event_bus import get_current_event
        from archivebox.core.models import Snapshot

        # Both explicit and projected batches reserve room via capacity().
        # A second semaphore frozen at startup strands later increases.
        async with db_context(serialize_sqlite=True):
            parent_event = crawl_start_event or get_current_event()
            if not isinstance(parent_event, CrawlStartEvent):
                raise RuntimeError("Snapshot events must be emitted from a CrawlStartEvent handler")
            crawl_start_event = parent_event
            snapshot = await self.load_snapshot_payload(snapshot_id, prepare=False)
            if snapshot["status"] in (Snapshot.DELETING_STATE, Snapshot.StatusChoices.PAUSED):
                return
            try:
                await sync_to_async(snapshot["_snapshot"].validate_url_for_archiving, thread_sensitive=True)()
            except ValidationError as err:
                if snapshot["status"] != "sealed":
                    await sync_to_async(snapshot["_snapshot"].seal, thread_sensitive=True)()
                logging.getLogger(__name__).warning("Refusing to archive invalid Snapshot URL %r: %s", snapshot["url"], err)
                return
            if snapshot["status"] == "sealed":
                await sync_to_async(run_snapshot_maintenance, thread_sensitive=True)(snapshot_id)
                return
            # Old queues may predate discovery filters (e.g. YouTube player
            # probes). Respect frozen overrides and never suppress an explicit
            # seed or a re-capture. A skipped URL has no downloaded_at.
            row = snapshot["_snapshot"]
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
                await sync_to_async(row.seal, thread_sensitive=True)()
                return
            config = normalize_runtime_config(snapshot["config"])
            # An explicitly empty selection must not fall back to the crawl.
            snapshot_selected_plugins = next(
                (
                    selected
                    for selected in (
                        self.requested_plugins,
                        snapshot["retry_plugins"] or None,
                        snapshot["selected_plugins"],
                        self.default_plugins,
                    )
                    if selected is not None
                ),
                None,
            )
            # All remaining URLs share the crawl budget, including explicitly
            # submitted roots. abx-dl only enforces the current snapshot's size.
            limit_stop_reason = await sync_to_async(snapshot["_snapshot"].crawl.limit_stop_reason, thread_sensitive=True)(
                config=config,
                verify_output_size=True,
                check_url_limit=False,
            )
            if limit_stop_reason in ("crawl_max_size", "crawl_timeout"):
                await sync_to_async(row.crawl.pause_for_limit, thread_sensitive=True)(unstarted=row)
                return
            derived_config = normalize_runtime_config(self.derived_config)
            plugins = self.catalog.select(snapshot_selected_plugins) if snapshot_selected_plugins is not None else self.catalog

            def configure(payload):
                config = normalize_runtime_config(payload["config"])
                config["ABX_RUNTIME"] = "archivebox"
                if self.requested_plugins is not None or snapshot["retry_plugins"]:
                    _enable_requested_plugins(config, plugins)
                # The stored access decision can veto public disclosure even
                # when runtime settings would enable it.
                if "PERMISSIONS" not in _environment_config():
                    config["PERMISSIONS"] = payload["permissions"]
                if payload["permissions"] != "public" or config["PERMISSIONS"] != "public":
                    config["ARCHIVEDOTORG_ENABLED"] = False
                return config

            config = configure(snapshot)
            assert self.algorithm is not None
            setup = self.algorithm.setup
            # Shared setup reads the group's config until it has finished.
            completed = await self.snapshot_service.run(
                crawl_start_event,
                snapshot,
                config=config,
                derived=derived_config,
                configure=configure,
                catalog=plugins,
                factory=self.algorithm.snapshot_service,
                timeout=snapshot_attempt_timeout(plugins, config),
                publish_config=setup is None or setup.done(),
                abort_requested=self.abort_requested,
            )
            if completed and self.process_discovered_snapshots_inline:
                await self.refill()


def run_crawl(crawl_id: str, **options: Unpack[CrawlOptions]) -> None:
    from archivebox.crawls.models import Crawl
    from django.conf import settings

    with crawl_lifecycle_lock(crawl_id, capture=True):
        CrawlRunner.start(
            lambda: CrawlRunner(Crawl.objects.get(id=crawl_id), **options),
            name=f"archivebox-crawl-{crawl_id}",
            check_shutdown=raise_if_shutdown_requested,
            operation=lambda: plugin_operation(
                "CrawlRunner.run",
                normalize_runtime_config(settings.CONFIG),
                attributes={**current_process_attributes(), "crawl.id": str(crawl_id)},
            ),
            retry_deferred=options.get("wait_for_resources", True) and options.get("schedule_all_crawls", False),
        )


async def _run_binary(binary_id: str) -> None:
    from archivebox.services.binary_service import ArchiveBoxBinaryService
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.orchestrator import publish_config_events
    from archivebox.services.machine_service import MachineService
    from archivebox.services.process_service import ProcessService as PersistedProcessService
    from abx_dl.services.binary_service import PluginBinaryEnvService
    from archivebox.services.tag_service import TagService

    from archivebox.config.common import get_config
    from archivebox.machine.models import Binary, Machine

    binary = await Binary.objects.aget(id=binary_id)
    config = get_config(include_machine=False)
    machine = await sync_to_async(Machine.current, thread_sensitive=True)()
    derived_config = normalize_runtime_config(
        machine.config,
        exclude_keys=RUNTIME_REPORTING_CONFIG_KEYS | {"SECRET_KEY", "_SECRET_KEY_DB", "_COLLECTION_ID"},
    )
    config = config.for_crawl()
    config = normalize_runtime_config(config)
    bus = create_bus(
        name=_bus_name("ArchiveBox_binary", str(binary.id)),
        total_timeout=1800.0,
        config=config,
    )
    PersistedProcessService(bus)
    binary_process_service = ArchiveBoxBinaryService(bus)
    BinaryService(bus, lib_dir=Path(config["ABXPKG_LIB_DIR"]))
    TagService(bus)
    MachineService(bus)
    catalog = get_plugin_catalog()
    config["ABX_RUNTIME"] = "archivebox"
    PluginBinaryEnvService(bus, catalog=catalog)
    HookProcessService(bus, emit_jsonl=False, interactive_tty=False, env_filter=filter_crawl_env)
    await publish_config_events(bus, config, derived_config)

    request = bus.emit(
        BinaryRequestEvent(
            name=binary.name,
            binproviders=binary.binproviders,
            overrides=binary.overrides or None,
            extra_context={
                "plugin_name": "archivebox",
                "hook_name": "archivebox_binary_run",
                "output_dir": str(binary.output_dir),
                "binary_id": str(binary.id),
                "machine_id": str(binary.machine_id),
            },
        ),
    )
    try:
        await request.now(first_result=True)
    finally:
        await bus.wait_until_idle()
        await binary_process_service.flush_missing_finalizers()
    resolved = await bus.find(BinaryEvent, child_of=request, past=True, future=False, name=binary.name)
    if isinstance(resolved, BinaryEvent):
        # Resolution can succeed while a DB projection handler fails. Surface
        # that failure instead of returning success with a queued Binary.
        await resolved.event_results_list()


def run_binary(binary_id: str) -> None:
    asyncio.run(_run_binary(binary_id))


def run_snapshot_maintenance(snapshot_id: str, *, output_dir: Path | None = None) -> bool:
    from archivebox.core.models import Snapshot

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


def run_due_crawl(
    crawl,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    def process(crawl):
        if crawl.is_paused:
            _runner_console_line(crawl=crawl, status="PAUSED")
            return True
        if crawl.status in (crawl.StatusChoices.QUEUED, crawl.StatusChoices.STARTED):
            from archivebox.core.models import Snapshot

            result = reconcile_group(
                crawl,
                crawl.snapshot_set.all(),
                runnable=Snapshot.RUNNABLE_STATES,
                open_states=Snapshot.OPEN_STATES,
                lock_seconds=lock_seconds,
                finished=crawl.is_finished,
                finish=crawl.advance_lifecycle,
            )
            if result is not None:
                return result
            run_crawl(
                str(crawl.id),
                on_admission=partial(_runner_console_line, crawl=crawl),
                process_discovered_snapshots_inline=True,
                interactive_interrupts=interactive_interrupts,
                schedule_all_crawls=schedule_all_crawls,
                wait_for_resources=wait_for_resources,
            )
            return True

        if crawl.status == crawl.StatusChoices.SEALED:
            if not type(crawl).claim_for_worker(crawl, lock_seconds=lock_seconds):
                return False
            _runner_console_line(crawl=crawl, status="SEALED")
            crawl.cleanup_runtime()
            crawl.update_and_requeue(retry_at=None)
            return True

        crawl.update_and_requeue(retry_at=None)
        return True

    return dispatch(
        crawl,
        lock=crawl_lifecycle_lock(str(crawl.id), blocking=False, capture=True),
        fields=("status", "retry_at", "modified_at"),
        process=process,
    )


def run_due_snapshot(
    snapshot,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    runtime_config=None,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    def process(snapshot):
        from archivebox.core.models import Snapshot

        parent_reconciled = snapshot.reconcile_parent_lifecycle(lock_seconds=lock_seconds)
        if parent_reconciled is not None:
            if parent_reconciled:
                snapshot.refresh_from_db()
                if snapshot.status == Snapshot.StatusChoices.SEALED and snapshot.fs_migration_needed:
                    return run_snapshot_maintenance(str(snapshot.id))
            return parent_reconciled

        if snapshot.is_paused:
            # Paused work never executes out of band. ArchiveResult rows are
            # historical projections and are not rewritten as scheduler state.
            snapshot.restore_paused_scheduler_marker()
            return True
        if snapshot.status == Snapshot.StatusChoices.SEALED:
            if not Snapshot.claim_for_worker(snapshot, lock_seconds=lock_seconds):
                return False
            return run_snapshot_maintenance(str(snapshot.id))

        from archivebox.config.common import get_config
        from archivebox.plugins.discovery import get_enabled_plugins

        config = get_config(crawl=snapshot.crawl, persona=snapshot.crawl.resolve_persona())
        # The effective catalog includes required dependencies, unlike the raw
        # selector. Plan shared-browser lifecycle from the same flags as hooks.
        chrome_selected = "chrome" in get_enabled_plugins(config=config)
        from archivebox.crawls.base_algorithm import snapshot_admission

        grouped = (
            uses_crawl_claims()
            or snapshot_admission(config)
            or (chrome_selected and str(config.get("CHROME_ISOLATION") or "crawl").lower() == "crawl")
        )

        # A group drains siblings under the parent lock. Only maintenance
        # needs a child lease in that case, and only after checking liveness.
        def claim() -> bool:
            return snapshot.claim_processing_lock(lock_seconds=lock_seconds, refresh=True)

        if not grouped and not claim():
            return False
        # An expired lease can still have a live process. Defer both paths
        # before migrating files or launching a second sequence.
        running = snapshot.process_set.filter(status="running").order_by("pk")
        if any(proc.is_running for proc in cast(PagedQuerySet, running).paged_iterator(chunk_size=100)):
            snapshot.update_and_requeue(retry_at=timezone.now() + timedelta(seconds=lock_seconds))
            return True
        if snapshot.fs_migration_needed:
            if grouped and not claim():
                return False
            lease = {"status": snapshot.status, "retry_at": snapshot.retry_at}
            if snapshot.fs_migration_needed:
                snapshot.migrate_filesystem_to_current_version()
            if grouped:
                # Let the group select this child immediately, unless another
                # worker changed the lease while the files were being copied.
                if not snapshot.safe_update({"retry_at": timezone.now()}, refresh=True, extra_filter=lease):
                    return False
            else:
                snapshot.refresh_from_db()
        if grouped:
            # The crawl owner drains all siblings even without Chrome. A
            # future parent retry can coexist with due children after a restart.
            if not uses_crawl_claims() and not snapshot.crawl.claim_processing_lock(lock_seconds=lock_seconds):
                return False
            run_crawl(
                str(snapshot.crawl_id),
                on_admission=partial(_runner_console_line, crawl=snapshot.crawl),
                process_discovered_snapshots_inline=True,
                interactive_interrupts=interactive_interrupts,
                schedule_all_crawls=schedule_all_crawls,
                wait_for_resources=wait_for_resources,
            )
            return True
        if snapshot.status == Snapshot.StatusChoices.QUEUED:
            snapshot.start_processing()
            snapshot.refresh_from_db()
        if snapshot.status != Snapshot.StatusChoices.STARTED:
            return True
        run_crawl(
            str(snapshot.crawl_id),
            on_admission=partial(_runner_console_line, crawl_id=snapshot.crawl_id, snapshot=snapshot),
            claimed_snapshot=(str(snapshot.id), snapshot.status, snapshot.retry_at),
            snapshot_ids=[str(snapshot.id)],
            selected_plugins=None,
            process_discovered_snapshots_inline=True,
            interactive_interrupts=interactive_interrupts,
            wait_for_resources=wait_for_resources,
        )
        return True

    return dispatch(snapshot, lock=crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False, capture=True), reload=True, process=process)


def run_due_binary(binary, *, lock_seconds: int) -> bool:
    from archivebox.crawls.locks import binary_lifecycle_lock

    def process(binary):
        if binary.status == binary.StatusChoices.INSTALLED:
            return True
        if not binary.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        run_binary(str(binary.id))
        return True

    return dispatch(binary, lock=binary_lifecycle_lock(str(binary.id)), process=process)


async def _run_install(plugin_names: list[str] | None = None) -> None:
    from abx_dl.models import Snapshot as AbxSnapshot
    from archivebox.services.binary_service import ArchiveBoxBinaryService
    from abxpkg.binary_service import BinaryService
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.orchestrator import publish_config_events, run_install_event
    from abx_dl.cli import LiveBusUI, ProgressConsole
    from archivebox.services.machine_service import MachineService
    from archivebox.services.process_service import ProcessService as PersistedProcessService
    from abx_dl.services import PluginBinariesService
    from abx_dl.services.binary_service import PluginBinaryEnvService
    from archivebox.services.tag_service import TagService
    from abx_dl.orchestrator import compute_install_phase_timeout, get_install_plugins

    from archivebox.config.common import get_config
    from archivebox.machine.models import Machine
    from archivebox.plugins.discovery import get_enabled_plugins, prepare_installed_static_assets
    from archivebox.search.backends import get_available_backends

    catalog = get_plugin_catalog()
    config = get_config(include_machine=False)
    machine = await sync_to_async(Machine.current, thread_sensitive=True)()
    derived_config = normalize_runtime_config(
        machine.config,
        exclude_keys=RUNTIME_REPORTING_CONFIG_KEYS | {"SECRET_KEY", "_SECRET_KEY_DB", "_COLLECTION_ID"},
    )
    config = config.for_crawl()
    config = normalize_runtime_config(config)
    bus = create_bus(name="ArchiveBox_install", total_timeout=3600.0, config=config)
    PersistedProcessService(bus)
    binary_process_service = ArchiveBoxBinaryService(bus)
    BinaryService(bus)
    TagService(bus)
    MachineService(bus)
    live_stream = None
    bus_destroyed = False

    try:
        if plugin_names:
            selected_plugins = catalog.select(plugin_names)
        else:
            # Follow the same scan eligibility as search and "archivebox version".
            # An explicit install request can still provision a fallback scanner.
            available = {plugin.name for plugin in get_available_backends(config).values()}
            selected_plugins = catalog.select(
                get_enabled_plugins(config=config),
                disabled_names=[name for name, plugin in catalog.items() if plugin.config.search_scan and name not in available],
            )
        if not selected_plugins:
            return
        plugins_label = ", ".join(plugin_names) if plugin_names else f"enabled ({len(selected_plugins)} of {len(catalog)} available)"
        install_config = dict(config)
        for plugin in selected_plugins.values():
            if plugin.enabled_key in plugin.config.properties:
                install_config[plugin.enabled_key] = True
        install_config["ABX_RUNTIME"] = "archivebox"
        install_timeout = compute_install_phase_timeout(get_install_plugins(selected_plugins), install_config)
        timeout_seconds = config["TIMEOUT"]
        stdout_is_tty = sys.stdout.isatty()
        stderr_is_tty = sys.stderr.isatty()
        interactive_tty = stdout_is_tty or stderr_is_tty
        ui_console = None
        live_ui = None

        if interactive_tty:
            stream = sys.stderr if stderr_is_tty else sys.stdout
            if os.path.exists("/dev/tty"):
                try:
                    live_stream = open("/dev/tty", "w", buffering=1, encoding=stream.encoding or "utf-8")
                    stream = live_stream
                except OSError:
                    live_stream = None
            try:
                terminal_size = os.get_terminal_size(stream.fileno())
                terminal_width = terminal_size.columns
                terminal_height = terminal_size.lines
            except (AttributeError, OSError, ValueError):
                terminal_size = shutil.get_terminal_size(fallback=(160, 40))
                terminal_width = terminal_size.columns
                terminal_height = terminal_size.lines
            ui_console = ProgressConsole(
                file=stream,
                force_terminal=True,
                width=terminal_width,
                height=terminal_height,
                _environ={
                    "COLUMNS": str(terminal_width),
                    "LINES": str(terminal_height),
                },
            )

        with TemporaryDirectory(prefix="archivebox-install-") as temp_dir:
            output_dir = Path(temp_dir)
            if ui_console is not None:
                live_ui = LiveBusUI(
                    bus,
                    total_hooks=_count_selected_hooks(selected_plugins, None),
                    timeout_seconds=timeout_seconds,
                    ui_console=ui_console,
                    interactive_tty=interactive_tty,
                )
                live_ui.print_intro(
                    url="install",
                    output_dir=output_dir,
                    plugins_label=plugins_label,
                )
            with live_ui if live_ui is not None else nullcontext():
                try:
                    HookProcessService(bus, emit_jsonl=False, interactive_tty=interactive_tty, env_filter=filter_crawl_env)
                    PluginBinaryEnvService(bus, catalog=selected_plugins)
                    install_snapshot = AbxSnapshot(url="")
                    PluginBinariesService(
                        bus,
                        catalog=selected_plugins,
                        auto_install=True,
                        install_plugins=get_install_plugins(selected_plugins),
                        output_dir=output_dir,
                        snapshot=install_snapshot,
                    )
                    await publish_config_events(bus, install_config, derived_config)
                    await run_install_event(bus, install_snapshot, output_dir, install_timeout)
                finally:
                    try:
                        await bus.wait_until_idle()
                        await binary_process_service.flush_missing_finalizers()
                    finally:
                        await bus.destroy(clear=False)
                        bus_destroyed = True
                # Explicit installs require every requested binary. Capture
                # shares the finalizers but must still run healthy plugins.
                if binary_process_service.install_error is not None:
                    raise binary_process_service.install_error
                await asyncio.to_thread(prepare_installed_static_assets, selected_plugins, install_config)
    finally:
        if not bus_destroyed:
            await bus.destroy(clear=False)
        try:
            if live_stream is not None:
                live_stream.close()
        except Exception:
            pass


def run_install(*, plugin_names: list[str] | None = None) -> None:
    asyncio.run(_run_install(plugin_names=plugin_names))


def snapshot_queue(*, interactive_interrupts=False, wait_for_resources=True, schedule_all_crawls=False, runtime_config=None):
    from archivebox.core.models import Snapshot

    return ModelQueue(
        Snapshot,
        partial(
            run_due_snapshot,
            lock_seconds=60,
            interactive_interrupts=interactive_interrupts,
            runtime_config=runtime_config,
            schedule_all_crawls=schedule_all_crawls,
            wait_for_resources=wait_for_resources,
        ),
        select=queue_policy().select,
        owned=lambda row: owned_crawl_ids().filter(crawl_id=row.crawl_id).exists(),
    )


def _scheduled_crawls():
    from archivebox.crawls.models import Crawl, CrawlSchedule

    return (
        CrawlSchedule.objects.filter(is_enabled=True)
        .annotate(
            _last_run_created_at=Subquery(
                Crawl.objects.filter(schedule_id=OuterRef("pk")).order_by("-created_at").values("created_at")[:1],
            )
        )
        .select_related("template", "template__created_by")
        .defer("template__urls", "template__config", "template__notes")
    )


def _scheduled_rules():
    from archivebox.api.snapshot_rules import tick

    seen = set()
    cursor = None

    def check():
        nonlocal cursor
        try:
            cursor = tick(seen, cursor)
        except Exception:
            logging.getLogger(__name__).exception("Could not check scheduled snapshot rules")

    return check


def _deletions(deletion, operation, interval):
    from archivebox.workers.archive_jobs import archive_jobs, run_next_archive_job
    from archivebox.core.models import Snapshot
    from archivebox.storage.cleanup import pending_persona_deletions

    def delete(since):
        with operation("Snapshot.delete_requested"):
            archive_jobs()[Snapshot.DELETING_STATE]["run"](batch_size=100, drain=True, requested_after=since)

    def drain():
        from archivebox.storage.backends import archive_storage
        from archivebox.storage.cleanup import drain_deletions

        drain_deletions(archive_storage(), local_only=True)

    return BackgroundService(
        deletion,
        interval=interval,
        before=run_next_archive_job,
        run=delete,
        after=drain,
        pending=lambda since: archive_jobs()[Snapshot.DELETING_STATE]["scan"](since).exists(),
        sweep=lambda: pending_persona_deletions(include_storage=True).exists(),
    )


def _filesystem_maintenance(deletion):
    from archivebox.core.models import Snapshot

    if not deletion.active.is_set() and (snapshot := Snapshot.pending_maintenance().first()):
        with crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False) as claimed:
            if claimed and Snapshot.claim_for_worker(snapshot, lock_seconds=60):
                return run_snapshot_maintenance(str(snapshot.id))
    return False


def _crawl_queues(crawl_id, interactive_interrupts, daemon, runtime_config, foreground_runner_command):
    from archivebox.crawls.base_algorithm import preferred_crawl_id
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot

    options = dict(interactive_interrupts=interactive_interrupts, wait_for_resources=not daemon)
    snapshots = snapshot_queue(**options, runtime_config=runtime_config, schedule_all_crawls=crawl_id is None)
    maintenance = snapshot_queue(**options, runtime_config=runtime_config)
    crawls = ModelQueue(
        Crawl,
        partial(run_due_crawl, lock_seconds=10, schedule_all_crawls=crawl_id is None, **options),
        select=queue_policy().select,
        owned=lambda row: owned_crawl_ids().filter(crawl_id=row.pk).exists(),
    )

    def foreground_allowed():
        from archivebox.core.takeover_util import command_owns_foreground_runner

        # A foreground command can register between selection and claim.
        return foreground_runner_command is None or command_owns_foreground_runner(foreground_runner_command, data_dir=CONSTANTS.DATA_DIR)

    return GroupQueue(
        groups=crawls,
        tasks=snapshots,
        maintenance=maintenance,
        policy=queue_policy(),
        preferred=preferred_crawl_id if daemon and not crawl_id and uses_crawl_claims() else None,
        allowed=foreground_allowed,
        cleanup=(
            Q(crawl__status=Crawl.StatusChoices.SEALED, status=Snapshot.StatusChoices.STARTED),
            Q(crawl__status=Crawl.StatusChoices.PAUSED, status__in=Snapshot.RUNNABLE_STATES),
            Q(status__in=Snapshot.OPEN_STATES),
        ),
    )


def _binaries():
    from archivebox.machine.models import Binary, Machine

    queue = ModelQueue(Binary, partial(run_due_binary, lock_seconds=60), select=queue_policy().select)
    return queue.run_due(queue.due(machine=Machine.current()).exclude(status=Binary.StatusChoices.INSTALLED))


def _next_delay(crawl_id):
    from archivebox.machine.models import Process

    # A foreground add can borrow the server's supervisor, so its
    # process root can be SERVER. Exiting would respawn on every idle pass.
    from archivebox.core.takeover_util import foreground_runner_owner

    owner = foreground_runner_owner(data_dir=CONSTANTS.DATA_DIR)
    if owner is None or owner.process_type != Process.TypeChoices.ADD:
        return 0
    return queue_policy().next_delay(compact_uuid(crawl_id))


def _wait_for_crawl(operation, pass_started, idle_seconds):
    from archivebox.crawls.models import Crawl

    with operation("wait_for_db_change"):
        wait_for_db_change(
            "archivebox_crawl_queued",
            lambda: not Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED, created_at__gte=pass_started).exists(),
            timeout=idle_seconds,
        )


def run_pending_crawls(
    *,
    daemon: bool = False,
    crawl_id: str | None = None,
    maintenance_only: bool = False,
    interactive_interrupts: bool = False,
    skip_sealed_snapshot_maintenance: bool = False,
    foreground_runner_command: Process | None = None,
) -> int:
    from archivebox.config.common import get_config
    from archivebox.core.recovery_util import recover_orchestrator_state
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process

    # A supervised server starts a dedicated --maintenance-only child.
    # A standalone runner still owns its collection when no supervisor
    # supplies that process. One-shot commands keep their existing scope.
    maintain = maintenance_only or not daemon or os.environ.get("SUPERVISOR_PROCESS_NAME") != "worker_runner"
    runtime_config = get_config()
    operation_config = normalize_runtime_config(runtime_config)
    operation_attributes = current_process_attributes()
    if crawl_id is not None:
        operation_attributes["crawl.id"] = str(crawl_id)
    operation = partial(plugin_operation, config=operation_config, attributes=operation_attributes)
    deletion = BackgroundJob("snapshot-delete")
    idle_seconds = 2.0
    queues: list[Callable[[], bool]] = []
    idle = []
    scanner = None

    if crawl_id is None:
        from archivebox.importers.service import tick

        if not maintenance_only:
            queues.append(partial(tick, daemon=daemon))
        periodic: list[Callable[[], object]] = []
        background = None
        if maintain and daemon:
            from archivebox.core.rescan import continuous_rescan

            scanner = continuous_rescan
            background = _deletions(deletion, operation, idle_seconds)
            periodic.append(partial(background, full=True))
        if daemon and not maintenance_only:
            periodic.append(_scheduled_rules())
        if maintain:
            retention = Retention((ArchiveResult, Snapshot, Crawl, Process))
            if not daemon:
                periodic.append(partial(Snapshot.delete_requested, batch_size=100))
            periodic.append(retention.expire)
            idle.append(Periodic(60 if daemon else 0, (retention.repair,), last=0))
        queues.append(Periodic(60 if daemon else 1, periodic))
        if background is not None:
            queues.append(background)
        if daemon and not maintenance_only:
            queues.append(partial(dispatch_schedules, _scheduled_crawls))

    if maintenance_only:
        queues.append(partial(_filesystem_maintenance, deletion))
    else:
        groups = _crawl_queues(crawl_id, interactive_interrupts, daemon, runtime_config, foreground_runner_command)
        queues.append(
            partial(groups.run_due, crawl_id, busy=deletion.active.is_set, maintain=maintain and not skip_sealed_snapshot_maintenance)
        )
        if crawl_id is None:
            queues.append(_binaries)

    return run_pending(
        Scheduler(queues=queues, idle=idle),
        daemon=daemon,
        idle_seconds=idle_seconds,
        check_shutdown=raise_if_shutdown_requested,
        read_only=collection_read_only,
        recover=None if maintenance_only else partial(recover_orchestrator_state, crawl_id=crawl_id),
        scanner=scanner,
        config=runtime_config,
        optimize=run_db_optimize if maintain else None,
        next_delay=partial(_next_delay, crawl_id) if crawl_id else None,
        wait=partial(_wait_for_crawl, operation),
        operation=partial(operation, "run_pending_crawls"),
        logger=logging.getLogger(__name__),
    )
