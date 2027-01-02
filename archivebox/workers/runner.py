from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import partial
from django_abx_model_workers.scheduler import (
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
from typing import TYPE_CHECKING, Any, Literal, TextIO, TypedDict, Unpack, cast
from uuid import UUID

from asgiref.sync import sync_to_async
from django_abxbus import db_context
from django.db.models import OuterRef, Q, Subquery
from archivebox.crawls.base_algorithm import queue_policy
from django.utils import timezone

# Idle schedulers need queue models, not capture services or event validators.
# Import those at the operation that uses them so server startup does not
# compete with HTTP workers to initialize an unused capture runtime.
if TYPE_CHECKING:
    from archivebox.crawls.models import Crawl
    from abxbus import BaseEvent
    from abx_dl.cli import LiveBusUI
    from abx_dl.events import CrawlAbortEvent, CrawlEvent, CrawlPromptEvent, CrawlStartEvent, SnapshotEvent
    from archivebox.crawls.base_algorithm import BaseAlgorithm, StartProfile
    from archivebox.machine.models import NetworkInterface, Process

from django_abx_model_workers.events import (
    TaskSetAdmissionEvent,
    WorkerStartEvent,
    WorkerStopEvent,
    WorkerFlushEvent,
    WorkerCleanupEvent,
    TaskSetReleaseEvent,
    TaskStopEvent,
)
from django_abx_model_workers.task_sets import AdmissionOptions, TaskSetRunner
from archivebox.workers.resource_admission import resource_admission

from archivebox.config.common import (
    ArchiveBoxBaseConfig,
    filter_crawl_env,
    normalize_runtime_config,
    _environment_config,
)
from django_abx_search.pagination.models import PagedQuerySet
from archivebox.misc.db import collection_read_only, run_db_optimize, uses_crawl_claims
from django_supervisord_takeover.shutdown_util import foreground_shutdown_signals, raise_if_shutdown_requested
from archivebox.plugins.discovery import (
    current_process_attributes,
    enable_requested_plugins,
    get_plugin_catalog,
    plugin_operation,
    register_plugin_eventbus,
    snapshot_attempt_timeout,
)
from django_abx_plugins.selection import parse_plugin_selection
from django_abx_model_workers.queues import TaskSetQueue, reconcile_task_set
from django_compact_uuid import compact_uuid
from archivebox.config.constants import CONSTANTS
from django_abx_model_workers.claims import after_lifecycle_locks, claim_lost
from archivebox.crawls.locks import crawl_lifecycle_lock, owned_crawl_ids


def parse_crawl_input(
    source: str,
    output_dir: Path,
    config,
    *,
    parser_name="auto",
    derived_config=None,
    persona=None,
    plugins=None,
    overrides=None,
    limit=0,
):
    from abx_dl.orchestrator import parse_input

    # In auto mode each enabled input hook decides what it can read.
    # An explicit PARSER selects input independently of capture PLUGINS.
    catalog = get_plugin_catalog()
    runtime_config = normalize_runtime_config(config)
    input_hooks = {name: plugin.enabled_key for name, plugin in catalog.items() if plugin.config.x_accepts_internal_input}
    # A capture selector hides unlisted parsers. A submitted False is an
    # actual exclusion, even when the last selected parser was switched off.
    disabled = {name for name, key in input_hooks.items() if (overrides or {}).get(key) is False}
    if parser_name not in {"auto", "url_list"}:
        parser = {"json": "jsonl", "atom": "rss", "wallabag_atom": "rss", "csv": "txt", "tsv": "txt"}.get(parser_name, parser_name)
        catalog = catalog.select([parser if parser.startswith("parse_") else f"parse_{parser}_urls"], disabled_names=disabled)
        enable_requested_plugins(runtime_config, catalog)
    else:
        # A custom input hook can be selected without declaring an enable flag.
        selected = input_hooks.keys() & set(parse_plugin_selection(plugins) or ())
        if selected:
            catalog = catalog.select(selected, disabled_names=disabled)
        elif plugins and not any(runtime_config.get(key) for key in input_hooks.values()):
            from archivebox.config.common import get_config
            from archivebox.machine.models import Machine

            # A saved selector also masks flags during Machine config loading.
            # Resolve input defaults without it, leaving capture settings alone.
            machine = Machine.current_readonly(fields=("config",)) or Machine()
            machine.config = {**(machine.config or {}), "PLUGINS": ""}
            own_config = get_config(machine=machine, persona=persona, overrides={"PLUGINS": ""}, include_env=False)
            names = [name for name, key in input_hooks.items() if own_config.get(key)]
            enable_requested_plugins(runtime_config, catalog.select(names, disabled_names=disabled))

    def input_env(env):
        # The crawl limit applies after filtering and deduplication. Only
        # previews cap raw input records before emitting discovery events.
        return {**filter_crawl_env(env), "CRAWL_MAX_URLS": str(limit)}

    return asyncio.run(
        parse_input(
            source,
            catalog,
            output_dir,
            config=runtime_config,
            derived_config=normalize_runtime_config(derived_config),
            runtime="archivebox",
            emit_jsonl=False,
            env_filter=input_env,
        ),
    )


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


def _stream_hook_stdout(line: str) -> bool:
    # CrawlRunner projects discovery from urls.jsonl, including plugin
    # provenance and depth checks. Sending every link again through the bus can
    # keep a finished parser busy for minutes. Intake uses its own service
    # and still needs Snapshot events. Keep diagnostics, tags and results.
    if not line.startswith("{"):
        return True
    try:
        return json.loads(line).get("type") != "Snapshot"
    except ValueError:
        return True


def ensure_background_runner() -> bool:
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.supervisord_util import RUNNER_WORKER, supervisord
    from django_supervisord_takeover.supervisord_util import get_worker

    supervisor = supervisord().get_existing_supervisord_process()
    runner_worker = get_worker(supervisor, "worker_runner") if supervisor else None
    if isinstance(runner_worker, dict) and runner_worker.get("statename") in ("STARTING", "RUNNING"):
        return False
    if supervisor is not None:
        supervisord().start_worker(supervisor, RUNNER_WORKER())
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
        task_set=partial(run_due_crawl, lock_seconds=10, schedule_all_crawls=True, wait_for_resources=False),
    )


class CrawlOptions(TypedDict, total=False):
    snapshot_ids: Sequence[str | UUID] | None
    selected_plugins: list[str] | None
    show_progress: bool
    interactive_interrupts: bool
    config_overrides: dict[str, Any] | None
    schedule_all_crawls: bool
    wait_for_resources: bool
    claimed_snapshot: tuple[str, str, datetime] | None
    report_admission: bool
    admission_snapshot: Any


class CrawlRunner(TaskSetRunner["Crawl", str | UUID, ArchiveBoxBaseConfig | dict[str, Any], "BaseAlgorithm"]):
    logger = logging.getLogger(__name__)
    task_label = "Snapshot"
    error_message = "One or more snapshot tasks failed"

    thread_name = "archivebox-crawl"
    spare_task_set = staticmethod(_spare_crawl_id)
    run_spare = staticmethod(_run_spare_crawl)

    def __init__(self, crawl: Crawl, **options: Unpack[CrawlOptions]):
        from archivebox.services import bus_name, create_bus, register_services
        from archivebox.personas.runtime import PersonaRuntime
        from archivebox.services.archive_result_service import ArchiveResultService
        from abx_dl.events import CrawlAbortEvent, CrawlPromptEvent, CrawlStartEvent
        from archivebox.services.crawl_service import CrawlService
        from abx_dl.services.archive_result_service import ArchiveResultService as HookArchiveResultService
        from abx_dl.services.process_service import ProcessService as HookProcessService
        from archivebox.services.snapshot_service import SnapshotService

        schedule_all_crawls = options.get("schedule_all_crawls", False)
        wait_for_resources = options.get("wait_for_resources", True)
        interactive_interrupts = options.get("interactive_interrupts", False)
        selected_plugins = options.get("selected_plugins")
        shared = schedule_all_crawls and not wait_for_resources and uses_crawl_claims()
        super().__init__(
            crawl,
            task_set_id=str(crawl.id),
            abort_event=CrawlAbortEvent,
            admission=resource_admission,
            slots=_daemon_slots if shared else None,
            bus=create_bus(name=bus_name("ArchiveBox", str(crawl.id)), total_timeout=3600.0),
        )
        self.catalog = get_plugin_catalog()
        self.algorithm: BaseAlgorithm | None = None
        # Register in release order. abxbus runs every serial handler even
        # if a prior write failed, and each service rechecks ownership.
        self.bus.on(TaskSetReleaseEvent, self.on_TaskSetReleaseEvent)
        self.profile = PersonaRuntime(crawl, self.bus, self.catalog)
        # Flush consecutive URL filter decisions before the next process
        # starts, or before cleanup if the last hook was filtered.
        self.config_overrides = dict(options.get("config_overrides") or {})
        self.snapshot_service = SnapshotService(
            self.bus,
            crawl_id=str(crawl.id),
            catalog=self.catalog,
            config_overrides=self.config_overrides,
            requested_plugins=selected_plugins,
            profile=self.profile,
            worker=self,
        )
        self.results = ArchiveResultService(self.bus)
        self.process_service = HookProcessService(
            self.bus,
            emit_jsonl=False,
            interactive_tty=interactive_interrupts,
            env_filter=filter_crawl_env,
        )
        self.process_service.stdout_filter = _stream_hook_stdout
        self.persisted_process_service, self.binary_process_service, self.machine_service = register_services(
            self.bus,
            crawl=True,
        )
        self.crawl_service = CrawlService(self.bus, crawl_id=str(crawl.id))
        self.schedule_all_crawls = schedule_all_crawls
        # Requeueing on transient I/O pressure releases the claim between
        # siblings. Wait with the same owner and browser instead. Shutdown,
        # takeover, cancellation and lease loss still interrupt admission.
        self.requeue_on_pressure = (not wait_for_resources or schedule_all_crawls) and not uses_crawl_claims()
        self._admission_snapshot = options.get("admission_snapshot")
        self.claimed = options.get("claimed_snapshot")
        self.admit_snapshot = None
        self.show_progress = options.get("show_progress", True)
        self.interactive_interrupts = interactive_interrupts
        self.bus.on(CrawlAbortEvent, self.on_CrawlAbortEvent)
        if interactive_interrupts:
            self.bus.on(CrawlPromptEvent, self.on_CrawlPromptEvent)

        HookArchiveResultService(self.bus, emit_jsonl=False, catalog=self.catalog)
        self.requested_plugins = selected_plugins
        self.selected_plugins = selected_plugins
        self._crawl_plugins = (crawl.config or {}).get("PLUGINS") or ""
        self.initial_snapshot_ids = options.get("snapshot_ids")
        self._batch: list[str] = []
        self._first: list[str | UUID] = []
        if options.get("report_admission"):
            self.bus.on(TaskSetAdmissionEvent, self.on_TaskSetAdmissionEvent)
        self.bus.on(WorkerStartEvent, self.on_WorkerStartEvent)
        self.bus.on(WorkerStopEvent, self.on_WorkerStopEvent)
        self.bus.on(WorkerFlushEvent, self.on_WorkerFlushEvent)
        self.bus.on(WorkerCleanupEvent, self.on_WorkerCleanupEvent)
        self.bus.on(TaskStopEvent, self.on_TaskStopEvent__stop_hooks)
        self.bus.on(CrawlStartEvent, self.on_CrawlStartEvent)
        self.base_config: ArchiveBoxBaseConfig | dict[str, Any] = {}
        self.derived_config: dict[str, Any] = {}
        self.primary_url = ""
        self.crawl_output_dir = ""
        self._live_stream: TextIO | None = None
        self._live_ui: LiveBusUI | None = None

    def execution_interrupted(self) -> bool:
        """Owner loss preserves work; handled stops retain the owner's terminal facts."""
        # A failed setup used to precede every snapshot. Early downloads do
        # not make those incomplete attempts eligible for sealing or upload.
        setup = self.algorithm.setup if self.algorithm is not None else None
        if setup and setup.done() and (setup.cancelled() or setup.exception() is not None):
            return True
        return super().execution_interrupted()

    async def on_CrawlAbortEvent(self, event: CrawlAbortEvent) -> None:
        if event.user_initiated:
            # Exit 130 alone cannot distinguish a user's abort from a worker
            # displaced by takeover. Tell the owning add command explicitly
            # so it exits instead of reclaiming and restarting this crawl.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                (sys.__stderr__ or sys.stderr).write("ARCHIVEBOX_CRAWL_ABORTED\n")
                (sys.__stderr__ or sys.stderr).flush()

    def _interrupt_hook(self) -> None:
        from abx_dl.events import CrawlPauseEvent

        if self.user_aborted:
            # Only terminate processes owned by this command.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            os.write((sys.__stderr__ or sys.stderr).fileno(), b"\n[!] Forcing aborted crawl to exit now.\n")
            self.process_service.force_kill_owned_processes()
            os._exit(130)

        if self.draining:
            self.request_abort(user=True)
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            stream = self._live_stream if self._live_stream is not None and not self._live_stream.closed else (sys.__stderr__ or sys.stderr)
            os.write(stream.fileno(), b"\nAborting crawl - finishing shutdown... Ctrl+C again to force exit.\n")

        elif self.prompting:
            self.choose_interrupt_action("abort")
        else:
            # The signal handler only transports intent. abx-dl owns the
            # foreground process and decides whether to pause or abort.
            self.bus.emit(CrawlPauseEvent())

    async def on_CrawlPromptEvent(self, event: CrawlPromptEvent) -> Literal["abort", "retry", "skip"]:
        from abx_dl.services.process_service import ProcessService as HookProcessService

        hook_name = event.hook_name
        rendered = self._live_ui.show_interrupt_prompt(hook_name) if self._live_ui is not None else False
        if sys.stdin.isatty():
            # Direct run is itself the outer terminal owner. Keep its asyncio
            # loop alive so background completions render above the prompt. No
            # supervisor parent exists here to consume an IPC prompt request.
            choice = (
                await HookProcessService.read_interrupt_choice(
                    hook_name,
                    render=not rendered,
                    is_active=lambda: self._abort is None,
                    on_abort=lambda: self.request_abort(user=True),
                )
                or "abort"
            )
            if choice == "abort" and not self.user_aborted:
                # Also cover an inactive prompt that defaulted to abort. A
                # typed answer is recorded at the keypress by on_abort above.
                self.request_abort(user=True)
            return choice

        # A supervised worker has log pipes instead of terminal input. Its add
        # parent owns the same shared reader and returns the answer via signals.
        stream = sys.__stderr__ or sys.stderr
        stream.write("ARCHIVEBOX_HOOK_INTERRUPTED " + json.dumps({"hook_name": hook_name, "rendered": rendered}) + "\n")
        stream.flush()

        return await self.interrupt_choice()

    def _request_abort_from_signal(self, sig: signal.Signals) -> None:
        self.shutdown(sig, daemon=os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1")

    async def cancelled(self) -> bool:
        from archivebox.crawls.models import Crawl

        return await super().cancelled() or await Crawl.objects.filter(id=self.task_set.id, status=Crawl.StatusChoices.SEALED).aexists()

    async def admission_stopped(self, *, refresh_config: bool = False) -> bool:
        from archivebox.crawls.models import Crawl

        if self._abort is not None or claim_lost():
            return True
        if await sync_to_async(collection_read_only)():
            return True
        # Pause only stops admission. Read it and cancellation from the same
        # row so a pause turning into a cancellation cannot slip between polls.
        if refresh_config:
            # Refill needs current config and persona, never the URL intake.
            await self.task_set.arefresh_from_db(fields=["status", "config", "persona"])
            status = self.task_set.status
            selection = (self.task_set.config or {}).get("PLUGINS")
        else:
            from django.db.models.fields.json import KT

            status, selection = await Crawl.objects.values_list("status", KT("config__PLUGINS")).aget(id=self.task_set.id)
        # Shared setup belongs to the selection this runner started with.
        # A retained PATCH may have paused and resumed between polls. Drain
        # active hooks, then let a fresh runner prepare the changed selection.
        return status in Crawl.INACTIVE_STATES or (selection or "") != self._crawl_plugins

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
            crawl__status=self.task_set.StatusChoices.STARTED,
        )
        stop = Q(status=Snapshot.DELETING_STATE) | (Q(pk__in=list(self.snapshot_service.executions.active)) & stop_capture)
        stopped = Snapshot.objects.filter(stop, pk__in=active_ids).values_list("pk", "status")
        async for snapshot_pk, status in stopped:
            snapshot_id = str(compact_uuid(snapshot_pk))
            if not self.stopped(snapshot_id):
                reason = "pause" if status == Snapshot.StatusChoices.PAUSED else "cancel"
                await self.deliver(TaskStopEvent(task_id=snapshot_id, reason=reason))

    async def on_TaskStopEvent__stop_hooks(self, event: TaskStopEvent) -> None:
        service = self.snapshot_service.executions.active.get(event.task_id)
        if service:
            if event.reason == "pause":
                await self.process_service.pause_snapshot_hooks(service.request)
            else:
                self.process_service.force_stop_snapshot(service.request)

    async def watch_for_cancelled_crawl(self, parent_event: BaseEvent, *, poll_interval: float = 1.0) -> None:
        from abx_dl.events import CrawlAbortEvent

        seen_rules = set()

        async def check(active_ids):
            from archivebox.api.snapshot_rules import tick

            await sync_to_async(tick)(seen_rules, active_ids=active_ids)

        if await self.watch(
            poll_interval=poll_interval,
            check=check if self.schedule_all_crawls and os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1" else None,
            error_message="Could not check active snapshot rules",
        ):
            # The DB watcher also runs outside handlers, where event.bus is
            # unavailable. Preserve the caller's lifecycle for that path.
            await self.deliver(CrawlAbortEvent(user_initiated=False, event_parent_id=parent_event.event_id))

    async def load(self) -> list[str]:
        start_profile = partial(self.profile.start_profile, asyncio.get_running_loop())
        # DNS checks for a seed list and persona preparation can take
        # seconds. Sharing Django's default executor here strands other
        # crawls' hook completions before they even reach the database.
        async with db_context():
            snapshot_ids = await sync_to_async(self.load_run_state, thread_sensitive=True)(start_profile=start_profile)
        register_plugin_eventbus(self.bus, normalize_runtime_config(self.base_config))
        return snapshot_ids

    async def on_TaskSetAdmissionEvent(self, event: TaskSetAdmissionEvent) -> None:
        _runner_console_line(crawl=self.task_set, snapshot=self._admission_snapshot)

    async def on_WorkerStartEvent(self, event: WorkerStartEvent) -> None:
        self._batch = await self.load()
        self._live_ui = self._create_live_ui()
        if self._live_ui:
            self._live_ui.__enter__()

    async def on_WorkerStopEvent(self, event: WorkerStopEvent) -> None:
        await self.process_service.stop()

    async def on_WorkerFlushEvent(self, event: WorkerFlushEvent) -> None:
        await self.binary_process_service.flush_missing_finalizers()

    async def on_WorkerCleanupEvent(self, event: WorkerCleanupEvent) -> None:
        try:
            if self._live_ui:
                self._live_ui.__exit__(None, None, None)
        finally:
            if self._live_stream is not None:
                try:
                    self._live_stream.close()
                except Exception:
                    pass
                self._live_stream = None

    async def on_TaskSetReleaseEvent(self, event: TaskSetReleaseEvent) -> None:
        from archivebox.services.binary_service import project_abxpkg_derived_cache_to_db

        # The library is shared across crawls. Discovering its
        # binaries must not hold up operations on this crawl.
        # Startup can fail before config is loaded. Preserve that exception.
        if claim_lost() or not self.base_config:
            return
        lib_dir = self.base_config["ABXPKG_LIB_DIR"]
        archive_dir = CONSTANTS.ARCHIVE_DIR.resolve()
        overlaps_archive = lib_dir.is_relative_to(archive_dir) or archive_dir.is_relative_to(lib_dir)
        projection = partial(project_abxpkg_derived_cache_to_db, lib_dir)
        async with db_context():
            if overlaps_archive or not after_lifecycle_locks(projection):
                await sync_to_async(projection, thread_sensitive=True)()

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
            await super().run()

    def defer(self, **options: Unpack[AdmissionOptions]) -> bool:
        from archivebox.core.models import Snapshot

        return self.admission.defer(
            self.task_set,
            self.task_set.snapshot_set,
            runnable=Snapshot.RUNNABLE_STATES,
            minimum_free=lambda: int(self.configuration()["MEMORY_MIN_FREE"]),
            logger=self.logger,
            message="Capture admission deferred for crawl %s: %s",
            **options,
        )

    async def enqueue(self, snapshot_id: str | UUID) -> None:
        # The ORM and event records must address the same lease.
        await super().enqueue(str(compact_uuid(snapshot_id)))

    async def renew_task_set(self, until: datetime) -> None:
        from archivebox.crawls.models import Crawl

        await Crawl.objects.filter(id=self.task_set.id, status=Crawl.StatusChoices.STARTED).aupdate(
            retry_at=until,
            modified_at=timezone.now(),
        )

    async def renew_task(self, key: str, until: datetime) -> bool | None:
        renewed = await self.snapshot_service.renew_lease(key, until)
        if renewed is False:
            from archivebox.core.models import Snapshot
            from archivebox.workers.models import RETRY_AT_MAX

            # A crawl pause replaces every active deadline with the pause
            # marker. The runner still owns these hooks until cleanup drains
            # them. Reporting ownership loss would cancel their cleanup owner.
            owned = Snapshot.objects.filter(pk=key, crawl_id=self.task_set_id)
            current = await owned.values_list("status", "retry_at", "crawl__status").afirst()
            if current == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX, self.task_set.StatusChoices.PAUSED):
                return None
            # Pause and resume can both happen between heartbeats. A queued
            # replacement needs the previous hooks to flush before it starts.
            # A different STARTED lease still signals genuine ownership loss.
            if current and current[0] == Snapshot.StatusChoices.QUEUED and not self.stopped(key):
                await self.deliver(TaskStopEvent(task_id=key, reason="pause"))
        return renewed

    def limits(self, config: ArchiveBoxBaseConfig | dict[str, Any]) -> tuple[int, int, int]:
        assert self.algorithm is not None
        return int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]), int(config["MEMORY_MIN_FREE"]), self.algorithm.waiting_for_host

    def configuration(self):
        from archivebox.config.common import get_config

        return get_config(crawl=self.task_set, overrides=self.config_overrides)

    def higher_priority(self, active: list[str]) -> bool:
        return self.schedule_all_crawls and queue_policy().higher_priority(self.task_set_id, active)

    def pending(self, active_snapshot_ids: Sequence[str | UUID], slots: int) -> list[str | UUID]:
        from archivebox.core.models import Snapshot

        snapshots = self.task_set.snapshot_set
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

            return ready_snapshots(pending, busy, self.algorithm, slots, self.admit_snapshot, self.task_set.pk)
        return [pk for pk, _ in self.algorithm.pending_snapshots(pending, busy, slots)]

    def load_run_state(self, *, start_profile: StartProfile | None = None) -> list[str]:
        from archivebox.config.common import get_config

        self.primary_url = self.crawl_service.prepare(self.task_set)
        machine, current_iface, current_process = self.machine_service.prepare()
        self.profile.resolve()
        self.base_config = get_config(crawl=self.task_set, overrides=self.config_overrides)
        # The merged user payload owns auth paths and binary selections. The
        # install phase publishes resolved binaries; stale machine paths must
        # not override explicit runtime settings before that phase runs.
        env = _environment_config()
        self.derived_config = self.machine_service.derived_config(machine, self.base_config, env)
        self.crawl_output_dir = self.crawl_service.prepare_output(self.task_set)
        snapshot_ids = self.select_snapshots(env)
        # Parse and deduplicate before copying browser state. An empty import
        # has no capture runtime to prepare; a large persona otherwise blocks
        # the collection scheduler just to be deleted during finalization.
        if snapshot_ids:
            self.prepare_algorithm(current_iface, start_profile)
            assert self.algorithm is not None
            services: tuple[Callable[[], None], ...] = (
                partial(self.machine_service.start_services, current_process, self.base_config, self.selected_plugins),
                partial(self.persisted_process_service.record_crawl_config, machine, self.profile.persona, self.task_set),
                partial(self.profile.prepare, self.base_config, env, self.algorithm.start_profile),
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
            self.task_set.max_depth,
            self.max_concurrent_tasks,
            self.base_config,
            start_profile,
        )
        stream_urls = self.algorithm.stream_urls
        self.process_service.stdout_filter = lambda line: stream_urls() or _stream_hook_stdout(line)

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
        if self.task_set.is_paused:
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
                self.task_set.snapshot_set.filter(id__in=snapshot_ids)
                if self.requested_plugins is None
                else self.task_set.snapshot_set.none()
            )
        else:
            # Preserve breadth-first URL order within the selected crawl.
            snapshot_ids = []
            pending = self.task_set.snapshot_set.filter(status__in=Snapshot.RUNNABLE_STATES, retry_at__lte=timezone.now()).order_by(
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
            if self.task_set.snapshot_set.exclude(status__in=[Snapshot.StatusChoices.SEALED, Snapshot.StatusChoices.PAUSED]).exists():
                return []
            created = self.create_initial_snapshots()
            snapshots = created or list(self.task_set.snapshot_set.filter(depth__in=[0, 1]).order_by("depth", "created_at", "pk"))
            snapshot_ids = [str(snapshot.id) for snapshot in snapshots]
        return snapshot_ids

    def create_initial_snapshots(self) -> list:
        if self.task_set.snapshot_set.exists():
            return []

        # Plain URL lists need no parser subprocess. Every other submitted
        # document is parsed by abx-dl and returned as discovery facts; only
        # those facts cross the ArchiveBox persistence boundary.
        parser_name = str(self.base_config.get("PARSER") or "auto").strip().lower()
        direct_urls = self.task_set.direct_urls(parser_name)
        if direct_urls:
            return self.task_set.create_discovered_snapshots(
                None,
                ({"url": url} for url in direct_urls),
                depth=0,
            )

        assert isinstance(self.base_config, ArchiveBoxBaseConfig)
        runtime_config = self.base_config.for_crawl_runtime(
            crawl=self.task_set,
            persona=self.profile.persona,
            crawl_output_dir=self.task_set.output_dir,
        )
        discovered = parse_crawl_input(
            self.task_set.urls,
            self.task_set.output_dir / "input",
            runtime_config,
            parser_name=parser_name,
            derived_config=self.derived_config,
            persona=self.profile.persona,
            plugins=self.base_config.get("PLUGINS"),
            overrides=self.task_set.config,
        )
        records = [snapshot.model_dump(mode="json") for snapshot in discovered]
        created = self.task_set.create_discovered_snapshots(None, records, depth=0)
        if created:
            self.primary_url = created[0].url
        return created

    def _create_live_ui(self) -> LiveBusUI | None:
        from abx_dl.cli import LiveBusUI
        from archivebox.services import count_selected_hooks, progress_console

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
        ui_console = progress_console(stream, interactive_tty)
        plugins_label = (
            f"all ({len(self.catalog)} available)" if self.selected_plugins is None else ", ".join(self.selected_plugins) or "none"
        )
        live_ui = LiveBusUI(
            self.bus,
            total_hooks=count_selected_hooks(self.catalog, self.selected_plugins),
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

    @asynccontextmanager
    async def task_set_event(self) -> AsyncGenerator[CrawlEvent | None]:
        from abx_dl.models import Snapshot as AbxSnapshot
        from abx_dl.orchestrator import prepare_crawl

        if not self._batch:
            yield None
            return
        root_snapshot_id = self._batch[0]

        # Shared setup and admission must see the same algorithm instance.
        algorithm = self.algorithm
        assert algorithm is not None
        # Startup already has one resource slot. Reserve its URL before
        # installing plugins or starting shared processes: a peer may have received
        # Retry-After for every remaining host on this network.
        first = []
        if self.initial_snapshot_ids is None and self.admit_snapshot:
            first = await sync_to_async(self.pending)([], 1)
            if not first:
                yield None
                return
            root_snapshot_id = str(first[0])
        payload = await self.snapshot_service.load_snapshot_payload(root_snapshot_id, prepare=False)
        config = normalize_runtime_config(payload.config)
        derived_config = normalize_runtime_config(self.derived_config)
        output_dir = Path(self.crawl_output_dir)
        plugins = self.catalog.select(self.selected_plugins)
        if algorithm.parallel:
            await self.measure_initial_cost()
        config["ABX_RUNTIME"] = "archivebox"
        if self.requested_plugins is not None:
            enable_requested_plugins(config, plugins)
        elif self.setup_plugins:
            enable_requested_plugins(config, self.catalog.select(sorted(self.setup_plugins)))
        abx_snapshot = AbxSnapshot(
            id=str(payload.snapshot.pk),
            url=payload.snapshot.url,
            depth=int(payload.snapshot.depth),
            crawl_id=str(self.task_set.id),
        )

        self._first = first
        crawl = await prepare_crawl(
            self.bus,
            snapshot=abx_snapshot,
            output_dir=output_dir,
            catalog=plugins,
            config=config,
            derived=derived_config,
            snapshot_timeout=snapshot_attempt_timeout(plugins, config),
            snapshot_count=int(config.get("CRAWL_MAX_URLS") or len(self._batch) or 1),
            crawl_service=algorithm.crawl_service,
        )
        from archivebox.misc.db import is_postgres
        from archivebox.progressmonitor.frames import serve_frames
        from archivebox.progressmonitor.metrics import publish_crawl_usage

        # Workers on other hosts cannot see this runner's temporary frames.
        # A preview is optional and must never hold up capture or shutdown.
        services = []
        if is_postgres() and any(plugin.config.snapshot_live_preview_route for plugin in plugins.values()):
            assert isinstance(self.base_config, ArchiveBoxBaseConfig)
            services.append(serve_frames(self.task_set.pk, self.snapshot_service.previews, self.base_config.TMP_DIR))
        services.append(publish_crawl_usage(self.task_set_id, self.persisted_process_service.running_hooks, self.base_config))
        async with self.services(*services, watcher=self.watch_for_cancelled_crawl(crawl)):
            await self.profile.ready()
            yield crawl

    async def on_CrawlStartEvent(self, event: CrawlStartEvent) -> None:
        self.snapshot_service.listen()
        await self.run_batch(event, self._batch, self.base_config, explicit=self.initial_snapshot_ids is not None, first=self._first)

    @asynccontextmanager
    async def task_event(self, task_id: str) -> AsyncGenerator[SnapshotEvent | None]:
        async with db_context(serialize_sqlite=True):
            payload = await self.snapshot_service.load_snapshot_payload(task_id, prepare=False)
            if not await sync_to_async(payload.eligible, thread_sensitive=True)():
                yield None
                return
            assert self.algorithm is not None
            async with self.snapshot_service.capture(
                payload,
                defaults=self.default_plugins,
                derived=normalize_runtime_config(self.derived_config),
                factory=self.algorithm.snapshot_service,
            ) as request:
                yield request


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

            result = reconcile_task_set(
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
                report_admission=True,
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

        return crawl.update_and_requeue(retry_at=None)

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
        from archivebox.services.snapshot_service import run_snapshot_maintenance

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
        from archivebox.crawls.base_algorithm import snapshot_admission
        from archivebox.personas.runtime import uses_shared_browser

        config = get_config(crawl=snapshot.crawl, persona=snapshot.crawl.resolve_persona())
        run_as_crawl = uses_crawl_claims() or snapshot_admission(config) or uses_shared_browser(config)

        # A crawl drains siblings under the parent lock. Only maintenance
        # needs a child lease in that case, and only after checking liveness.
        def claim() -> bool:
            return snapshot.claim_processing_lock(lock_seconds=lock_seconds, refresh=True)

        if not run_as_crawl and not claim():
            return False
        # An expired lease can still have a live process. Defer both paths
        # before migrating files or launching a second sequence.
        running = snapshot.process_set.filter(status="running").order_by("pk")
        if any(proc.is_running for proc in cast(PagedQuerySet, running).paged_iterator(chunk_size=100)):
            return snapshot.update_and_requeue(retry_at=timezone.now() + timedelta(seconds=lock_seconds))
        if snapshot.fs_migration_needed:
            if run_as_crawl and not claim():
                return False
            lease = {"status": snapshot.status, "retry_at": snapshot.retry_at}
            if snapshot.fs_migration_needed:
                snapshot.migrate_filesystem_to_current_version()
            if run_as_crawl:
                # Let the crawl select this child immediately, unless another
                # worker changed the lease while the files were being copied.
                if not snapshot.safe_update({"retry_at": timezone.now()}, refresh=True, extra_filter=lease):
                    return False
            else:
                snapshot.refresh_from_db()
        options = CrawlOptions(
            interactive_interrupts=interactive_interrupts,
            wait_for_resources=wait_for_resources,
        )
        if run_as_crawl:
            # A future parent retry can coexist with due children after a restart.
            if not uses_crawl_claims() and not snapshot.crawl.claim_processing_lock(lock_seconds=lock_seconds):
                return False
            options.update(
                report_admission=True,
                schedule_all_crawls=schedule_all_crawls,
            )
        else:
            # start_processing refreshes the row even on a lost claim. A
            # STARTED row may now belong to the worker that won the race.
            if snapshot.status == Snapshot.StatusChoices.QUEUED and not snapshot.start_processing():
                return False
            if snapshot.status != Snapshot.StatusChoices.STARTED:
                return True
            options.update(
                report_admission=True,
                admission_snapshot=snapshot,
                claimed_snapshot=(str(snapshot.id), snapshot.status, snapshot.retry_at),
                snapshot_ids=[str(snapshot.id)],
            )
        run_crawl(str(snapshot.crawl_id), **options)
        return True

    return dispatch(snapshot, lock=crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False, capture=True), reload=True, process=process)


def run_due_binary(binary, *, lock_seconds: int, explicit: bool = False) -> bool:
    from archivebox.services.binary_service import run_binary
    from archivebox.crawls.locks import binary_lifecycle_lock

    # Honour an explicit rerun of an installed tool, but skip a queued
    # request that another worker completed while we waited for the lock.
    rerun = explicit and binary.status == binary.StatusChoices.INSTALLED

    def process(binary):
        if binary.status == binary.StatusChoices.INSTALLED:
            if not rerun:
                return True
        elif explicit and binary.retry_at is None:
            # An unscheduled request can be claimed directly. Publishing it
            # as due first would let a competing worker take the same job.
            if not binary.update_and_requeue(retry_at=timezone.now() + timedelta(seconds=lock_seconds)):
                return False
        elif not binary.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        run_binary(str(binary.id))
        return True

    return dispatch(binary, lock=binary_lifecycle_lock(str(binary.id)), process=process)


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
            ),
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
    from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs, run_next_filesystem_background_job
    from archivebox.core.models import Snapshot
    from archivebox.storage.cleanup import pending_persona_deletions

    def delete(since):
        with operation("Snapshot.delete_requested"):
            filesystem_background_jobs()[Snapshot.DELETING_STATE]["run"](batch_size=100, drain=True, requested_after=since)

    def drain():
        from archivebox.storage.backends import archive_storage
        from archivebox.storage.cleanup import drain_deletions

        drain_deletions(archive_storage(), local_only=True)

    return BackgroundService(
        deletion,
        interval=interval,
        before=run_next_filesystem_background_job,
        run=delete,
        after=drain,
        pending=lambda since: filesystem_background_jobs()[Snapshot.DELETING_STATE]["scan"](since).exists(),
        sweep=lambda: pending_persona_deletions(include_storage=True).exists(),
    )


def _filesystem_maintenance(deletion):
    from archivebox.core.models import Snapshot
    from archivebox.services.snapshot_service import run_snapshot_maintenance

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
        from archivebox.core.takeover_util import foreground_runner

        # A foreground command can register between selection and claim.
        return foreground_runner_command is None or foreground_runner().owns(foreground_runner_command)

    return TaskSetQueue(
        task_sets=crawls,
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

    # A drained queue cannot need a wait. Looking up the foreground owner
    # first would probe Supervisor's socket directory under the deletion lock.
    delay = queue_policy().next_delay(compact_uuid(crawl_id))
    if delay <= 0:
        return 0

    # A foreground add can borrow the server's supervisor, so its
    # process root can be SERVER. Exiting would respawn on every idle pass.
    from archivebox.core.takeover_util import foreground_runner

    owner = foreground_runner().owner()
    if owner is None or owner.process_type != Process.TypeChoices.ADD:
        return 0
    return delay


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
        task_sets = _crawl_queues(crawl_id, interactive_interrupts, daemon, runtime_config, foreground_runner_command)
        queues.append(
            partial(task_sets.run_due, crawl_id, busy=deletion.active.is_set, maintain=maintain and not skip_sealed_snapshot_maintenance),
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
