from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import signal
import subprocess
import shutil
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from functools import partial
from itertools import batched
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, TextIO, cast
from uuid import UUID

from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.db.models import OuterRef, Q, Subquery
from django.db.models.fields.json import KT, KeyTextTransform
from django.utils import timezone
from abx_dl.catalog import PluginCatalog

# Idle schedulers need queue models, not capture services or event validators.
# Import those at the operation that uses them so server startup does not
# compete with HTTP workers to initialize an unused capture runtime.
if TYPE_CHECKING:
    from abxbus import BaseEvent
    from abxbus.event_bus import EventBus
    from abx_dl.cli import LiveBusUI
    from abx_dl.events import CrawlAbortEvent, CrawlStartEvent, SnapshotEvent
    from archivebox.core.models import Snapshot
    from archivebox.crawls.base_algorithm import BaseAlgorithm
    from archivebox.machine.models import Process

from archivebox.workers.resource_admission import (
    ProcessTreeMemorySample,
    RESOURCE_RECHECK_SECONDS,
    resource_admission,
    snapshot_memory_requirement,
)

from archivebox.config.common import (
    RUNTIME_REPORTING_CONFIG_KEYS,
    ArchiveBoxBaseConfig,
    filter_crawl_env,
    normalize_runtime_config,
    parse_delete_after,
    _environment_config,
    _is_cookie_file_config_key,
    _plugin_enabled_config_keys,
)
from archivebox.base_models.models import PagedQuerySet
from archivebox.misc.archive_ownership import same_archive_owner
from archivebox.misc.db import collection_read_only, run_db_optimize, uses_crawl_claims
from archivebox.core.shutdown_util import foreground_shutdown_signals, raise_if_shutdown_requested
from archivebox.plugins.discovery import current_process_attributes, get_plugin_catalog, plugin_operation, register_plugin_eventbus
from archivebox.plugins.selection import parse_plugin_selection
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS
from archivebox.uuid_compat import compact_uuid
from archivebox.config.constants import CONSTANTS
from archivebox.crawls.locks import after_lifecycle_locks, crawl_claim_lost, crawl_lifecycle_lock, owned_crawl_ids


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


def _shared_download(env: dict[str, str], path: Path) -> bool:
    # The scanner and hooks ship separately. During a rolling upgrade the
    # host must keep rejecting external links until both support them.
    try:
        from abx_plugins.plugins.base.download_cache import shared_file_metadata
    except ImportError:
        return False
    try:
        users = CONSTANTS.USERS_DIR.resolve(strict=True)
        if not same_archive_owner(users, path, path.resolve(strict=True)):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    return shared_file_metadata(path, env) is not None


def _set_plugin_cache(snapshot: Snapshot, config: dict[str, Any], *, create_outputs: bool) -> None:
    """Provide a user-owned plugin cache and isolate each recurring feed's history."""
    username = snapshot.crawl.created_by.username
    if username in {"", ".", ".."} or "/" in username or "\\" in username:
        raise ValueError("Username must be one cache directory component")
    plugins = CONSTANTS.CACHE_DIR / "users" / username / "plugins"
    config["PLUGIN_CACHE_DIR"] = str(plugins)
    if create_outputs:
        # A redirected user directory could expose another account's downloads.
        for directory in (plugins.parent.parent, plugins.parent, plugins):
            if directory.is_symlink():
                raise ValueError("Plugin cache directories must not be symlinks")
            directory.mkdir(mode=0o700, exist_ok=True, parents=True)

    # Only scheduled roots use native download histories for live discovery.
    if not snapshot.crawl.schedule_id or snapshot.depth != 0:
        return
    if parse_delete_after(config.get("DELETE_AFTER")):
        # A feed without retained history must still fetch new items.
        config["GALLERYDL_CACHE_TTL"] = config["YTDLP_CACHE_TTL"] = 0
        return

    # Each run gets a new output directory. Keep history in the local cache
    # and isolate feeds even when two accounts use the same private URL.
    scope = [
        str(snapshot.crawl.schedule_id),
        str(snapshot.crawl.persona_id),
        snapshot.crawl.created_by_id,
        snapshot.permissions,
        snapshot.url,
    ]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    for plugin, suffix in (("GALLERYDL", ".sqlite3"), ("YTDLP", ".txt")):
        ttl = int(config.get(f"{plugin}_CACHE_TTL", 7776000))
        if not config.get(f"{plugin}_ENABLED") or not ttl:
            continue
        extra_key = f"{plugin}_ARGS_EXTRA"
        args = [*config[f"{plugin}_ARGS"], *config[extra_key]]
        if any(
            arg in {"--download-archive", "--no-download-archive", "--no-download", "--simulate", "--skip-download", "-s"}
            or "archive=" in arg
            for arg in args
        ):
            continue
        history = plugins / plugin.lower() / f"{key}{suffix}"
        if create_outputs:
            if history.parent.is_symlink() or history.is_symlink():
                raise ValueError("Download history must not be a symlink")
            history.parent.mkdir(mode=0o700, exist_ok=True)
            # The previous hash already included the owner and schedule. Move
            # just this stream at first use, without scanning anyone else's cache.
            legacy = CONSTANTS.CACHE_DIR / plugin.lower() / history.name
            if not history.exists() and legacy.is_file() and not legacy.parent.is_symlink() and not legacy.is_symlink():
                legacy.rename(history)
            # gallery-dl and yt-dlp append to their histories. Directory timestamps and
            # mtime therefore cannot define the start of a cache lifetime.
            if ttl > 0:
                start = history.with_suffix(".start")
                if start.is_symlink():
                    raise ValueError("Download history timestamp must not be a symlink")
                if not start.exists():
                    start.touch()
                    if history.exists():
                        mtime = history.stat().st_mtime
                        os.utime(start, (mtime, mtime))
                if time.time() - start.stat().st_mtime >= ttl:
                    history.unlink(missing_ok=True)
                    start.touch()
        extra = [*config[extra_key], "--download-archive", str(history)]
        # Only stop early on newest-first feeds. Other galleries may
        # append new media after a long prefix of previously seen items.
        if plugin == "GALLERYDL" and not any(arg.startswith(("--abort", "--terminate", "-A", "-T")) or "skip=" in arg for arg in args):
            extra.extend(
                ["--option", "extractor.twitter.likes.skip=abort:50", "--option", "extractor.twitter.bookmark.skip=abort:50"],
            )
        config[extra_key] = extra


def _enable_requested_plugins(config: dict[str, Any], plugins: PluginCatalog) -> None:
    # An explicit retry must still respect a worker's disabled plugins.
    env = _environment_config()
    for plugin in plugins.values():
        if plugin.enabled_key not in env and plugin.enabled_key in plugin.config.properties:
            config[plugin.enabled_key] = True


def _runner_task_context() -> contextvars.Context:
    from abxbus.event_bus import EventBus

    context = contextvars.copy_context()
    context.run(EventBus.current_event_context.set, None)
    context.run(EventBus.current_handler_id_context.set, None)
    context.run(EventBus.current_eventbus_context.set, None)
    return context


@asynccontextmanager
async def _runner_db_context(*, snapshot: bool = False):
    from asgiref.sync import AsyncToSync, ThreadSensitiveContext
    from django.db import connection, connections

    # Keep SQLite snapshot writes serialized. Crawl setup and teardown
    # need their own thread on either backend, unless a synchronous caller
    # already owns the connection.
    if (snapshot and connection.vendor != "postgresql") or getattr(AsyncToSync.executors, "current", None):
        yield
        return
    async with ThreadSensitiveContext() as context:
        try:
            yield
        finally:
            # A nested context borrows its caller's thread. Close only the
            # connections created on the thread we're about to release.
            if context.token:
                await sync_to_async(connections.close_all)()


def _is_external_task_cancelled(error: asyncio.CancelledError) -> bool:
    from abxbus.event_handler import EventHandlerAbortedError, EventHandlerCancelledError

    return not isinstance(error, (EventHandlerAbortedError, EventHandlerCancelledError))


async def _run_event_now(event, timeout: float | None = None):
    await event.now(timeout=timeout)
    await event.wait(timeout=timeout)
    await event.event_results_list()
    return event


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
_daemon_slots: dict[UUID, int] = {}


def _other_crawl_slots(pk):
    return sum(n for key, n in _daemon_slots.copy().items() if key != pk)


def _due_snapshots():
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    return Snapshot.objects.filter(
        retry_at__lte=timezone.now(),
        crawl__status__in=Crawl.RUNNABLE_STATES,
        status__in=Snapshot.RUNNABLE_STATES,
    )


def _spare_crawl_id():
    from archivebox.crawls.base_algorithm import preferred_crawl_id

    if not collection_read_only():
        return preferred_crawl_id(_due_snapshots(), spare=True)


def _run_spare_crawl(pk):
    from django.db import connections
    from archivebox.crawls.models import Crawl

    # Selection can race another daemon. Only the winner registers slots
    # and runs setup, using exactly the same admission as the main loop.
    try:
        with crawl_lifecycle_lock(str(pk), blocking=False, concurrent=True, capture=True) as claimed:
            if not claimed or collection_read_only():
                return
            snapshot = _due_snapshots().filter(crawl_id=pk).order_by("depth", "created_at", "pk").first()
            if snapshot:
                run_due_snapshot(snapshot, lock_seconds=60, schedule_all_crawls=True, wait_for_resources=False)
            elif crawl := Crawl.objects.filter(pk=pk, status=Crawl.StatusChoices.QUEUED, retry_at__lte=timezone.now()).first():
                run_due_crawl(crawl, lock_seconds=10, schedule_all_crawls=True, wait_for_resources=False)
    finally:
        connections.close_all()


class CrawlRunner:
    def __init__(
        self,
        crawl,
        *,
        snapshot_ids: Sequence[str | UUID] | None = None,
        selected_plugins: list[str] | None = None,
        process_discovered_snapshots_inline: bool = True,
        show_progress: bool = True,
        interactive_interrupts: bool = False,
        config_overrides: dict[str, Any] | None = None,
        schedule_all_crawls: bool = False,
        wait_for_resources: bool = True,
        claimed_snapshot: tuple[str, str, datetime] | None = None,
        on_admission: Callable[[], None] | None = None,
    ):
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

        self.crawl = crawl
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
        self.results = ArchiveResultService(self.bus, retries=self.snapshot_service.retries)
        self.process_service = HookProcessService(
            self.bus,
            emit_jsonl=False,
            interactive_tty=interactive_interrupts,
            env_filter=filter_crawl_env,
            interrupted_hook_prompt=self._prompt_in_foreground if interactive_interrupts else None,
        )
        self.process_service.stdout_filter = _stream_hook_stdout
        self.persisted_process_service = PersistedProcessService(self.bus)
        self.binary_process_service = ArchiveBoxBinaryService(self.bus, crawl=True)
        BinaryService(self.bus)
        TagService(self.bus)
        CrawlService(self.bus, crawl_id=str(crawl.id))
        MachineService(self.bus)
        self.process_discovered_snapshots_inline = process_discovered_snapshots_inline
        self.schedule_all_crawls = schedule_all_crawls
        self.shared_admission = schedule_all_crawls and not wait_for_resources and uses_crawl_claims()
        self._next_crawl_check = 0.0
        # Requeueing on transient I/O pressure releases the claim between
        # siblings. Wait with the same owner and browser instead. Shutdown,
        # takeover, cancellation and lease loss still interrupt admission.
        self._requeue_on_pressure = (not wait_for_resources or schedule_all_crawls) and not uses_crawl_claims()
        self.on_admission = on_admission
        self.claimed_snapshot = claimed_snapshot
        self.admit_snapshot = None
        self._scheduler_yielded = False
        self.show_progress = show_progress
        self.interactive_interrupts = interactive_interrupts
        self._interrupt_choice: asyncio.Future[Literal["abort", "retry", "skip"]] | None = None
        self._user_aborted = False
        self._execution_interrupted = False
        self.bus.on(CrawlAbortEvent, self.on_CrawlAbortEvent)
        self.config_overrides = dict(config_overrides or {})

        results = HookArchiveResultService(self.bus, emit_jsonl=False, catalog=self.catalog)
        # Both the process and result scans sanitize escaping links. Enable
        # sharing only when both can enforce the same host policy.
        self.shared_files = hasattr(self.process_service, "shared_file") and hasattr(results, "shared_file")
        if self.shared_files:
            self.process_service.shared_file = results.shared_file = _shared_download
        self.requested_plugins = selected_plugins
        self.selected_plugins = selected_plugins
        self.initial_snapshot_ids = snapshot_ids
        self.snapshot_tasks: dict[str, asyncio.Task[None]] = {}
        self._snapshot_events: dict[str, SnapshotEvent] = {}
        self._stopping_snapshot_ids = self.snapshot_service.stopping
        self.max_concurrent_snapshots = 1
        self._warmup_snapshot_id: str | None = None
        self._memory_baseline: int | None = None
        self._memory_peak_cost = 0
        self._memory_batch_remaining = 0
        self._memory_overlap: set[str] = set()
        self._memory_peak_sample: tuple[ProcessTreeMemorySample, int, int, int | None] | None = None
        self._observed_snapshot_cost: int | None = None
        self._resource_deferred = False
        self._initial_snapshot_admitted = False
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
        self.root_crawl_event_id: str | None = None
        self.root_crawl_start_event_id: str | None = None
        self._run_task: asyncio.Task[None] | None = None
        self._prepared_webhook_snapshots: set[str] = set()
        self._run_started = False
        self._skip_wait_until_idle = False
        # This is intentionally a synchronous OS-signal side channel, not bus
        # state. During SIGINT/SIGTERM/SIGHUP, asyncio.run() may already be
        # cancelling tasks and closing the loop, so abxbus cannot be relied on
        # for timely delivery of a final "stop now" event.
        self._signal_abort_requested = False
        self._last_lease_heartbeat_at = 0.0
        self._cancel_watcher: asyncio.Task[None] | None = None

    def execution_interrupted(self) -> bool:
        """Owner loss preserves work; handled stops retain the owner's terminal facts."""
        # A failed setup used to precede every snapshot. Early downloads do
        # not make those incomplete attempts eligible for sealing or upload.
        setup = self.algorithm.setup if self.algorithm is not None else None
        if setup and setup.done() and (setup.cancelled() or setup.exception() is not None):
            return True
        return self._execution_interrupted or crawl_claim_lost()

    async def on_CrawlAbortEvent(self, event: CrawlAbortEvent) -> None:
        self._signal_abort_requested = True
        # abx-dl decides whether a required resource failed and settles that
        # attempt. Do not mistake its handled failure for a displaced worker:
        # that would discard the terminal fact and leave a dangling STARTED row.
        self._execution_interrupted = self._execution_interrupted or (not event.user_initiated and not event.error)
        # An abort can arrive while the prompt transport is being established,
        # before another SIGINT sees _interrupt_choice. Release that waiter too;
        # shutdown must never depend on a subsequent keypress or IPC response.
        if self._interrupt_choice is not None and not self._interrupt_choice.done():
            self._interrupt_choice.set_result("abort")
        if event.user_initiated:
            self._user_aborted = True
            # Exit 130 alone cannot distinguish a user's abort from a worker
            # displaced by takeover. Tell the owning add command explicitly
            # so it exits instead of reclaiming and restarting this crawl.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                (sys.__stderr__ or sys.stderr).write("ARCHIVEBOX_CRAWL_ABORTED\n")
                (sys.__stderr__ or sys.stderr).flush()

    def _interrupt_hook(self) -> None:
        from abx_dl.events import CrawlPauseEvent

        if self._user_aborted:
            # An explicit abort is already draining hook groups with normal
            # grace periods. A further Ctrl+C requests immediate force exit.
            # This service owns only this runner's hook groups and children;
            # a server's supervisor or another foreground command is outside
            # the boundary. Tell a supervising add parent this was user intent
            # before bypassing the worker's normal finalization path.
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            os.write((sys.__stderr__ or sys.stderr).fileno(), b"\n[!] Forcing aborted crawl to exit now.\n")
            self.process_service.force_kill_owned_processes()
            os._exit(130)
        if self._run_task is None:
            # The crawl is already draining/finalizing; there is no live bus on
            # which to reopen a prompt. Remember the user's abort and finish the
            # cleanup that is already in progress. In particular do not hand a
            # second signal to Python's default handler in this teardown window.
            self._user_aborted = True
            if os.environ.get("SUPERVISOR_PROCESS_NAME"):
                os.write((sys.__stderr__ or sys.stderr).fileno(), b"ARCHIVEBOX_CRAWL_ABORTED\n")
            stream = self._live_stream if self._live_stream is not None and not self._live_stream.closed else (sys.__stderr__ or sys.stderr)
            os.write(stream.fileno(), b"\nAborting crawl - finishing shutdown... Ctrl+C again to force exit.\n")
            return
        if self._interrupt_choice is not None:
            self._choose_interrupt_action("abort")
            return

        async def dispatch() -> None:
            # ArchiveBox transports terminal intent; abx-dl alone decides pause
            # versus abort. No local counter may compete with its controller.
            await self.bus.emit(CrawlPauseEvent()).now()

        asyncio.get_running_loop().create_task(dispatch())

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
                    is_active=lambda: not self._signal_abort_requested,
                    on_abort=lambda: setattr(self, "_user_aborted", True),
                )
                or "abort"
            )
            if choice == "abort":
                # Also cover an inactive prompt that defaulted to abort. A
                # typed answer is recorded at the keypress by on_abort above.
                self._user_aborted = True
            return choice
        # A supervised worker has log pipes instead of terminal input. Its add
        # parent owns the same shared reader and returns the answer via signals.
        self._interrupt_choice = asyncio.get_running_loop().create_future()
        (sys.__stderr__ or sys.stderr).write(
            "ARCHIVEBOX_HOOK_INTERRUPTED " + json.dumps({"hook_name": hook_name, "rendered": rendered}) + "\n",
        )
        (sys.__stderr__ or sys.stderr).flush()
        try:
            return await self._interrupt_choice
        finally:
            self._interrupt_choice = None

    def _choose_interrupt_action(self, choice: Literal["abort", "retry", "skip"]) -> None:
        if self._interrupt_choice is not None and not self._interrupt_choice.done():
            if choice == "abort":
                self._user_aborted = True
            self._interrupt_choice.set_result(choice)

    def _request_abort_from_signal(self, sig: signal.Signals) -> None:
        # TERM cooperatively stops this owner; abx-dl drains its processes while
        # their bus is still available. This is best effort, not the correctness
        # boundary: SIGKILL/power loss may interrupt any await, so startup retires
        # stale Process rows and the next owner restarts the whole snapshot.
        # SIGINT instead uses the shared interactive/whole-abort controller.
        # Takeover/parent loss stops this execution owner, not the user's crawl
        # intent. Do not set _user_aborted or emit ARCHIVEBOX_CRAWL_ABORTED here:
        # the outer add may need to wait for the new owner and reclaim afterward.
        # Cancellation intentionally bypasses the interactive pause gate; a
        # waiting prompt must never keep a displaced worker or its hooks alive.
        self._signal_abort_requested = True
        self._execution_interrupted = True
        self._skip_wait_until_idle = True
        if not self._run_started and os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1":
            # A signal before run() starts has no async task or hooks to drain.
            # It must still be an unexpected supervisor exit, not a clean idle exit.
            raise SystemExit(128 + sig.value)
        # The foreground signal handler runs while the event loop may be in the
        # middle of shutdown. Flip cheap in-memory flags here and let normal
        # finally blocks do cleanup. Interactive SIGINT uses _interrupt_hook;
        # actual shutdown signals must cancel promptly in either mode.
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()

    async def crawl_is_cancelled(self) -> bool:
        from archivebox.crawls.models import Crawl

        if self._signal_abort_requested or crawl_claim_lost():
            return True
        return await Crawl.objects.filter(id=self.crawl.id, status=Crawl.StatusChoices.SEALED).aexists()

    async def hook_abort_requested(self) -> bool:
        # One watcher already reads durable cancellation once per second for the
        # entire crawl. Each hook polling SQLite again multiplies identical reads
        # by active hooks without improving that existing cancellation boundary.
        # Installation and standalone snapshot execution can precede the watcher;
        # keep their direct DB check until the shared lifecycle watcher is active.
        if self._cancel_watcher is None or self._cancel_watcher.done():
            return await self.crawl_is_cancelled()
        return self._signal_abort_requested

    async def admission_stopped(self, *, refresh_config: bool = False) -> bool:
        from archivebox.crawls.models import Crawl

        if self._signal_abort_requested or crawl_claim_lost():
            return True
        if await sync_to_async(collection_read_only)():
            return True
        # Pause only stops admission. Read it and cancellation from the same
        # row so a pause turning into a cancellation cannot slip between polls.
        if refresh_config:
            # Refill needs current config and persona, never the URL intake.
            await self.crawl.arefresh_from_db(fields=["status", "config", "persona"])
            crawl = self.crawl
        else:
            crawl = await Crawl.objects.only("status").aget(id=self.crawl.id)
        return crawl.is_paused or crawl.status == Crawl.StatusChoices.SEALED

    def active_snapshot_ids(self) -> list[str]:
        return [
            snapshot_id
            for snapshot_id, task in self.snapshot_tasks.items()
            if not task.done() and snapshot_id not in self._stopping_snapshot_ids
        ]

    async def stop_requested_snapshots(self) -> None:
        from archivebox.core.models import Snapshot

        active_ids = self.active_snapshot_ids()
        if not active_ids:
            return
        # Only captures emit SnapshotEvent. Maintenance of sealed rows must continue.
        # A crawl pause also marks its children paused but only stops admission.
        # Stop an individual capture promptly when its parent is still running.
        stop_capture = Q(status=Snapshot.StatusChoices.SEALED) | Q(
            status=Snapshot.StatusChoices.PAUSED,
            crawl__status=self.crawl.StatusChoices.STARTED,
        )
        stop = Q(status=Snapshot.DELETING_STATE) | (Q(pk__in=list(self._snapshot_events)) & stop_capture)
        stopped = Snapshot.objects.filter(stop, pk__in=active_ids).values_list("pk", "status")
        async for snapshot_pk, status in stopped:
            snapshot_id = str(compact_uuid(snapshot_pk))
            task = self.snapshot_tasks.get(snapshot_id)
            if task is None or task.done() or snapshot_id in self._stopping_snapshot_ids:
                continue
            self._stopping_snapshot_ids.add(snapshot_id)
            if (snapshot_event := self._snapshot_events.get(snapshot_id)) is not None:
                if status == Snapshot.StatusChoices.PAUSED:
                    await self.pause_snapshot_hooks(snapshot_event)
                else:
                    self.process_service.force_stop_snapshot(snapshot_event)

    async def pause_snapshot_hooks(self, snapshot: SnapshotEvent) -> None:
        from abx_dl.events import ProcessKillEvent, ProcessStartedEvent
        from abx_dl.process_utils import GRACEFUL_SHUTDOWN_TIMEOUT

        # Block new hooks and interrupt only this attempt's foreground work.
        # Normal cleanup then flushes recorders before closing their Chrome tab.
        snapshot._force_stop_signal.set()
        running = await self.bus.filter(
            ProcessStartedEvent,
            child_of=snapshot,
            past=True,
            future=False,
            where=lambda event: not event.is_background and event.subprocess.returncode is None,
        )
        kills = [
            ProcessKillEvent(
                event_parent_id=started.event_id,
                plugin_name=started.plugin_name,
                hook_name=started.hook_name,
                pid=started.pid,
                grace_period=min(started.timeout, GRACEFUL_SHUTDOWN_TIMEOUT),
            )
            for started in running
        ]
        await asyncio.gather(*(self.bus.emit(event).now() for event in kills))

    async def watch_for_cancelled_crawl(self, parent_event: BaseEvent, *, poll_interval: float = 1.0) -> None:
        from abx_dl.events import CrawlAbortEvent

        next_rule_check = time.monotonic() + 60
        seen_rules = set()
        while True:
            await asyncio.sleep(poll_interval)
            # A received control event already stopped admission. Echoing that
            # local flag as a new takeover would suppress abx-dl's terminal
            # facts during cleanup. This watcher only translates DB changes.
            if self._signal_abort_requested:
                return
            # DELETE commits the crawl seal and child deletion requests together.
            # Check the parent first so a commit between reads cannot trigger
            # graceful abort before we stop the deleted snapshots' writers.
            cancelled = await self.crawl_is_cancelled()
            await self.stop_requested_snapshots()
            # Ctrl+C can arrive while either database check yields. Do not
            # echo that local abort as a different execution owner's stop.
            if self._signal_abort_requested:
                return
            if cancelled:
                # The database watcher runs outside an event handler, where the
                # parent has no current bus. Preserve its lineage on our own bus.
                abort_event = self.bus.emit(CrawlAbortEvent(user_initiated=False, event_parent_id=parent_event.event_id))
                await _run_event_now(abort_event, abort_event.event_timeout)
                return
            # A long-running crawl occupies the outer scheduler. Its existing
            # cancellation watcher can still check the leases it owns.
            if (
                self.schedule_all_crawls
                and self.snapshot_tasks
                and time.monotonic() >= next_rule_check
                and os.environ.get("ARCHIVEBOX_RUNNER_DAEMON") == "1"
            ):
                from archivebox.api.snapshot_rules import tick as tick_rules

                next_rule_check = time.monotonic() + 60
                if active_ids := self.active_snapshot_ids():
                    # Rule failures must not stop the watcher that handles
                    # cancellation and terminates running hooks on deletion.
                    try:
                        await sync_to_async(tick_rules)(seen_rules, active_ids=active_ids)
                    except Exception:
                        logging.getLogger(__name__).exception("Could not check active snapshot rules")

    async def run(self) -> None:
        from archivebox.services.binary_service import project_abxpkg_derived_cache_to_db

        root_snapshot_id: str | None = None
        bus_destroyed = False
        run_state_loaded = False
        self._run_task = asyncio.current_task()
        self._run_started = True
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
            interrupt_handlers={
                signal.SIGINT: self._interrupt_hook,
                **(
                    {
                        signal.SIGUSR1: lambda: self._choose_interrupt_action("skip"),
                        signal.SIGUSR2: lambda: self._choose_interrupt_action("retry"),
                    }
                    if self.interactive_interrupts
                    else {}
                ),
            },
            raise_on_first_signal=False,
        ):
            try:
                if not await self.wait_for_resource_admission(claimed_snapshot=self.claimed_snapshot):
                    return
                if self.on_admission is not None:
                    self.on_admission()
                # Startup and its first snapshot are one admission. Browser
                # startup can itself cause reclaim; checking again immediately
                # would tear it down and repeat startup without doing any work.
                self._initial_snapshot_admitted = True
                run_state_loaded = True
                loop = asyncio.get_running_loop()

                def start_profile(copy, lock):
                    self._profile_copy = asyncio.run_coroutine_threadsafe(asyncio.to_thread(copy, lock), loop)

                # DNS checks for a seed list and persona preparation can take
                # seconds. Sharing Django's default executor here strands other
                # crawls' hook completions before they even reach the database.
                async with _runner_db_context():
                    snapshot_ids = await sync_to_async(self.load_run_state, thread_sensitive=True)(start_profile=start_profile)
                register_plugin_eventbus(self.bus, normalize_runtime_config(self.base_config))
                # Reuse the cost this process already learned even when a limit
                # is configured: the limit caps concurrency, it is not a reason
                # to re-measure. Otherwise every crawl start (switch, restart,
                # new submission) ran a solo warmup capture at half throughput.
                self._observed_snapshot_cost = resource_admission.observed_snapshot_cost
                live_ui = self._create_live_ui()
                self._live_ui = live_ui
                with live_ui if live_ui is not None else nullcontext():
                    try:
                        if snapshot_ids:
                            root_snapshot_id = snapshot_ids[0]
                            await self.run_crawl(root_snapshot_id, snapshot_ids)
                    finally:
                        self._run_task = None
                        try:
                            # Cancelling scheduler wrappers does not await the
                            # bus-owned foreground hooks. Keep their bus alive
                            # until abx-dl has emitted and projected completion;
                            # an idle timeout cannot establish that ownership
                            # boundary. Abrupt loss still restarts on next claim.
                            # Stop before cancelling snapshot wrappers: their
                            # finally blocks unregister cleanup/control consumers
                            # that the still-running owners must retain.
                            await self.process_service.stop()
                            await self.bus.wait_until_idle(timeout=1.0 if self._skip_wait_until_idle else 30.0)
                            await self.binary_process_service.flush_missing_finalizers()
                        except TimeoutError:
                            pass
                        finally:
                            await self.stop_snapshot_tasks()
                            await self.bus.destroy(clear=False)
                            bus_destroyed = True
            finally:
                if not bus_destroyed:
                    self._run_task = None
                    try:
                        await self.process_service.stop()
                    finally:
                        await self.stop_snapshot_tasks()
                        await self.bus.destroy(clear=False)
                if self._live_stream is not None:
                    try:
                        self._live_stream.close()
                    except Exception:
                        pass
                    self._live_stream = None
                if self._profile_copy is not None:
                    # Setup may never have started if ownership changed.
                    # Never remove the runtime underneath the copy process.
                    await asyncio.wait([asyncio.wrap_future(self._profile_copy)])
                if run_state_loaded and not crawl_claim_lost():
                    # The library is shared across crawls. Discovering its
                    # binaries must not hold up operations on this crawl.
                    lib_dir = self.base_config["ABXPKG_LIB_DIR"]
                    archive_dir = CONSTANTS.ARCHIVE_DIR.resolve()
                    overlaps_archive = lib_dir.is_relative_to(archive_dir) or archive_dir.is_relative_to(lib_dir)
                    projection = partial(project_abxpkg_derived_cache_to_db, lib_dir)
                    async with _runner_db_context():
                        if overlaps_archive or not after_lifecycle_locks(projection):
                            await sync_to_async(projection, thread_sensitive=True)()
                        await sync_to_async(self.finalize_run_state, thread_sensitive=True)()
                if self._user_aborted:
                    raise KeyboardInterrupt

    async def wait_for_resource_admission(self, *, claimed_snapshot: tuple[str, str, datetime] | None = None) -> bool:
        # Foreground callers and shared-collection runners retain the bus
        # while waiting. A single-node scheduler can reconsider other work.
        while True:
            if await self.admission_stopped():
                return False
            self._resource_deferred = await sync_to_async(defer_crawl_for_resources, thread_sensitive=True)(
                self.crawl,
                config_overrides=self.config_overrides,
                claimed_snapshot=claimed_snapshot if self._requeue_on_pressure else None,
                requeue=self._requeue_on_pressure,
            )
            if not self._resource_deferred:
                return True
            if self._requeue_on_pressure:
                return False
            await asyncio.sleep(RESOURCE_RECHECK_SECONDS)

    async def enqueue_snapshot(self, snapshot_id: str | UUID, crawl_start_event: CrawlStartEvent | None = None) -> None:
        # ORM queue reads return UUIDs; event records carry compact strings.
        # Use the shared UUID representation before task/lease lookup and the
        # preparation/cleanup guards, or later snapshots skip those projections.
        from abx_dl.events import CrawlStartEvent
        from abxbus.event_bus import get_current_event, in_handler_context

        snapshot_id = str(compact_uuid(snapshot_id))
        if self._resource_deferred or self._scheduler_yielded:
            return
        if not self._initial_snapshot_admitted and await sync_to_async(defer_crawl_for_resources, thread_sensitive=True)(
            self.crawl,
            excluded_snapshot_ids=list(self.snapshot_tasks),
            # Recheck the same capture count used for admission. Indexing
            # still owns a lease but has already released its producer slot.
            active_snapshots=self.algorithm.capacity(len(self.snapshot_tasks), self.max_concurrent_snapshots)[0]
            if self.algorithm
            else None,
            config_overrides=self.config_overrides,
            requeue=self._requeue_on_pressure,
        ):
            self._resource_deferred = True
            return
        if await self.admission_stopped():
            return
        task = self.snapshot_tasks.get(snapshot_id)
        if task is not None and not task.done():
            return
        current_event = crawl_start_event or get_current_event()
        if not isinstance(current_event, CrawlStartEvent) and in_handler_context():
            return
        # Admission already sampled the active tree for the entire batch.
        # Walking every renderer's page tables again between starts delays
        # siblings without changing the number of slots granted. Only an
        # idle tree needs a new baseline, and even that walk can block.
        if not any(not task.done() for task in self.snapshot_tasks.values()):
            self._memory_baseline = await asyncio.to_thread(resource_admission.process_tree_memory)
            self._memory_peak_cost = 0
            self._memory_peak_sample = None
            self._memory_batch_remaining = 0
            self._memory_overlap.clear()
            if self._observed_snapshot_cost is None:
                self._warmup_snapshot_id = snapshot_id
        if isinstance(current_event, CrawlStartEvent):
            task = asyncio.create_task(self.run_snapshot(snapshot_id, current_event), context=_runner_task_context())
        else:
            task = asyncio.create_task(self.run_snapshot(snapshot_id), context=_runner_task_context())
        self._initial_snapshot_admitted = False
        self.snapshot_tasks[snapshot_id] = task

        def forget_snapshot_control(owner: asyncio.Task[None]) -> None:
            # A queued attempt can finish without ever registering SnapshotEvent.
            # A delayed callback must not clear control for a replacement task.
            if self.snapshot_tasks.get(snapshot_id) in (None, owner):
                self._snapshot_events.pop(snapshot_id, None)
                self._stopping_snapshot_ids.discard(snapshot_id)

        task.add_done_callback(forget_snapshot_control)

    async def stop_snapshot_tasks(self) -> None:
        if not self.snapshot_tasks:
            return
        tasks = list(self.snapshot_tasks.values())
        if self._signal_abort_requested:
            done = {task for task in tasks if task.done()}
            pending = set(tasks) - done
        else:
            done, pending = await asyncio.wait(tasks, timeout=5.0)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)
        self.snapshot_tasks.clear()

    async def wait_for_snapshot_tasks(self, *, refill: Callable[[], Awaitable[None]] | None = None) -> bool:
        # Report when cancelled work closed admission even if draining raised no error.
        if refill is None:
            refill = self.enqueue_pending_snapshots_from_projection
        task_errors: list[Exception] = []
        stop_scheduling = False
        while True:
            pending_tasks: list[asyncio.Task[None]] = []
            for snapshot_id, task in list(self.snapshot_tasks.items()):
                if task.done():
                    if self.snapshot_tasks.get(snapshot_id) is task:
                        self.snapshot_tasks.pop(snapshot_id, None)
                    self._finish_warmup_snapshot(snapshot_id)
                    try:
                        task.result()
                    except asyncio.CancelledError as err:
                        if _is_external_task_cancelled(err):
                            raise
                        stop_scheduling = True
                    except Exception as err:
                        task_errors.append(err)
                        stop_scheduling = True
                    continue
                pending_tasks.append(task)
            if not pending_tasks:
                if task_errors:
                    if len(task_errors) == 1:
                        raise task_errors[0]
                    raise ExceptionGroup("One or more snapshot tasks failed", task_errors)
                if stop_scheduling:
                    return False
                if self._resource_deferred and not await self.wait_for_resource_admission():
                    return False
                await refill()
                if self._resource_deferred and not self._requeue_on_pressure:
                    continue
                if not self.snapshot_tasks:
                    return True
                continue
            await self.heartbeat_active_leases()
            # Idle downloads can make room for another URL before a single
            # snapshot seals. Coalesce completions without polling faster.
            signal = self.algorithm.refill if self.algorithm else None
            wake = asyncio.create_task(signal.wait()) if signal and not stop_scheduling else None
            try:
                waiting = [*pending_tasks, wake] if wake else pending_tasks
                done, _pending = await asyncio.wait(waiting, timeout=RESOURCE_RECHECK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if wake:
                    wake.cancel()
            if signal and wake in done:
                done = {task for task in done if task is not wake}
                signal.clear()
            if not done:
                if not stop_scheduling:
                    await refill()
                continue
            await self._observe_snapshot_memory()
            for task in done:
                for snapshot_id, tracked_task in list(self.snapshot_tasks.items()):
                    if tracked_task is task:
                        self.snapshot_tasks.pop(snapshot_id, None)
                        self._finish_warmup_snapshot(snapshot_id)
                        break
                try:
                    task.result()
                except asyncio.CancelledError as err:
                    if _is_external_task_cancelled(err):
                        raise
                    stop_scheduling = True
                except Exception as err:
                    task_errors.append(err)
                    stop_scheduling = True
            if self.snapshot_tasks and await self.admission_stopped():
                stop_scheduling = True
            if not stop_scheduling:
                await refill()

    async def _observe_snapshot_memory(self) -> int | None:
        if self._memory_baseline is None:
            return None
        # Linux proportional memory accounting walks every child's page tables.
        # Keep that work off the event loop so hooks and heartbeats can progress.
        baseline = self._memory_baseline
        snapshot_ids = set(self.snapshot_tasks)
        sample = await asyncio.to_thread(resource_admission.sample_process_tree_memory)
        # Completion can replace the batch while the sample runs. Its memory
        # must never be attributed to a different set of captures.
        if self._memory_baseline != baseline or set(self.snapshot_tasks) != snapshot_ids:
            return None
        if sample is not None:
            # Keep sampling overlapping captures: their average is a lower
            # bound on the largest capture's cost, not a reason to stop learning.
            # Count tracked tasks until their completion is consumed so finishing
            # a task does not attribute its resident bytes to its siblings.
            growth = max(0, sample.total_bytes - baseline)
            tracked = len(snapshot_ids)
            if self.algorithm:
                tracked = max(1, self.algorithm.active(tracked))
            # The process tree also includes tabs in concurrent crawls.
            total = tracked + _other_crawl_slots(self.crawl.pk) if self.shared_admission else tracked
            peak = growth // max(1, total)
            if peak > self._memory_peak_cost:
                if not self._memory_peak_cost:
                    self._memory_batch_remaining = tracked
                self._memory_peak_cost = peak
                self._memory_peak_sample = sample, total, growth, self._observed_snapshot_cost
            if self._observed_snapshot_cost is not None:
                self._observed_snapshot_cost = max(self._observed_snapshot_cost, self._memory_peak_cost)
            return growth
        return None

    def _finish_warmup_snapshot(self, snapshot_id: str) -> None:
        # Count a batch worth of completions, regardless of order. A single
        # slow download can outlive many whole captures in the other slots.
        # Waiting for its ID would keep an old peak for all those captures.
        # Overlapping work still contributes to every measured peak.
        if self._memory_batch_remaining:
            self._memory_batch_remaining -= 1
        # Several captures can drain together after a blocked DB write. Their
        # peaks already contributed to the previous estimate. Do not mistake
        # their shrinking tails for a second, cheaper batch while replacement
        # tabs are starting. Any one fresh completion is enough for learning.
        partial = snapshot_id in self._memory_overlap
        if partial:
            self._memory_overlap.remove(snapshot_id)
        else:
            self._memory_overlap.clear()
        if self.snapshot_tasks and (partial or self._memory_batch_remaining or not self._memory_peak_cost):
            return
        if self._memory_baseline is not None and self._memory_baseline > 0:
            prior_cost = resource_admission.observed_snapshot_cost
            if partial and self._memory_peak_cost < (prior_cost or 0):
                self._memory_peak_cost = 0
                self._memory_peak_sample = None
            # A trailing sibling can finish after the batch peak was consumed,
            # or Chrome can shrink between samples. Neither measures a new
            # per-snapshot cost. Only use the resident tree for a cold start.
            observed_cost = self._memory_peak_cost or prior_cost or self._memory_baseline
            # Reserve a larger peak immediately. After a smaller batch, halve
            # the gap to its measured cost: a single heavy page otherwise
            # prices ordinary pages like it for many more complete captures.
            resource_admission.observed_snapshot_cost = max(observed_cost, ((prior_cost or 0) + observed_cost) // 2)
            self._observed_snapshot_cost = resource_admission.observed_snapshot_cost

            # Admission can retain a peak long after the winning process tree
            # has changed. Log that sample once, not a later view of the tree.
            sample = tracked = growth = sample_prior_cost = None
            if self._observed_snapshot_cost > observed_cost:
                source = "prior_decay"
            elif self._memory_peak_sample is None:
                source = "prior" if prior_cost else "baseline_fallback"
            else:
                source = "sampled_peak"
                sample, tracked, growth, sample_prior_cost = self._memory_peak_sample
            logging.getLogger(__name__).info(
                "Snapshot admission: concurrency limit=%s, observed memory cost=%s bytes"
                " cost_source=%s previous_cost_bytes=%s baseline_bytes=%s"
                " sample_finished_unix_ns=%s sample_tracked_count=%s sample_growth_bytes=%s sample_previous_cost_bytes=%s"
                " sample_pss_bytes=%s sample_swap_bytes=%s sample_rss_fallback_bytes=%s",
                self.max_concurrent_snapshots,
                self._observed_snapshot_cost,
                source,
                prior_cost,
                self._memory_baseline,
                sample.finished_unix_ns if sample is not None else None,
                tracked,
                growth,
                sample_prior_cost,
                sample.pss_bytes if sample is not None else None,
                sample.swap_bytes if sample is not None else None,
                sample.rss_fallback_bytes if sample is not None else None,
            )
        # Keep the original idle baseline: taking a new one now would
        # subtract the replacements' resident memory from future samples.
        self._memory_peak_cost = 0
        self._memory_peak_sample = None
        self._memory_batch_remaining = 0
        self._memory_overlap = set(self.snapshot_tasks)
        self._warmup_snapshot_id = None

    async def heartbeat_active_leases(self) -> None:
        # These deadlines let interrupted work resume. The separate Process
        # heartbeat protects the whole crawl even while no snapshot is active.
        if self._run_task is None or crawl_claim_lost():
            return
        now_monotonic = time.monotonic()
        if now_monotonic - self._last_lease_heartbeat_at < 10.0:
            return
        self._last_lease_heartbeat_at = now_monotonic
        lease_until = timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
        active_snapshot_ids = [snapshot_id for snapshot_id, task in self.snapshot_tasks.items() if not task.done()]

        from archivebox.crawls.models import Crawl

        await Crawl.objects.filter(id=self.crawl.id, status=Crawl.StatusChoices.STARTED).aupdate(
            retry_at=lease_until,
            modified_at=timezone.now(),
        )
        for snapshot_id in active_snapshot_ids:
            renewed = await self.snapshot_service.renew_lease(snapshot_id, lease_until)
            if renewed is False:
                await self.stop_requested_snapshots()
                if snapshot_id in self._stopping_snapshot_ids:
                    continue
                task = self.snapshot_tasks.get(snapshot_id)
                if task is not None and not task.done():
                    task.cancel()

    async def drain_snapshot_tasks(self) -> None:
        task_errors: list[Exception] = []
        while self.snapshot_tasks:
            done, _pending = await asyncio.wait(list(self.snapshot_tasks.values()), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                for snapshot_id, tracked_task in list(self.snapshot_tasks.items()):
                    if tracked_task is task:
                        self.snapshot_tasks.pop(snapshot_id, None)
                        break
                try:
                    task.result()
                except asyncio.CancelledError as err:
                    if _is_external_task_cancelled(err):
                        raise
                except Exception as err:
                    task_errors.append(err)
        if task_errors:
            if len(task_errors) == 1:
                raise task_errors[0]
            raise ExceptionGroup("One or more snapshot tasks failed", task_errors)

    async def _snapshot_admission_capacity(self, config) -> tuple[list[str], int, str | None] | None:
        # Let the owning wait loop settle finished work and record its cost
        # before admission can replace the memory baseline.
        if any(task.done() for task in self.snapshot_tasks.values()):
            return None
        active_snapshot_ids = list(self.snapshot_tasks)
        active_memory = await self._observe_snapshot_memory() if active_snapshot_ids else None
        if any(task.done() for task in self.snapshot_tasks.values()):
            return None
        # The CPU quota caps running captures. Waiting for a plugin can
        # still leave room in a larger, explicitly configured window.
        window = int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]) or self.max_concurrent_snapshots
        assert self.algorithm is not None
        self.algorithm.update_limits(config)
        active, room = self.algorithm.capacity(len(active_snapshot_ids), window)
        if active_memory is not None and active < len(active_snapshot_ids):
            # Use the same per-URL average as the peak estimate. Once a tab
            # closes, keep its share out of the credit while it indexes, but
            # don't reserve the other tabs' resident pages a second time.
            active_memory = active_memory * active // len(active_snapshot_ids)
        blocked = 0
        other = 0
        if self.shared_admission:
            blocked = min(self.algorithm.waiting_for_host, max(0, active - 1))
            _daemon_slots[self.crawl.pk] = max(1, active - blocked)
            other = _other_crawl_slots(self.crawl.pk)
        available_slots, pressure = resource_admission.snapshot_slot_decision(
            self.max_concurrent_snapshots,
            active - blocked + other,
            self._observed_snapshot_cost,
            crawl_id=str(self.crawl.id),
            minimum_free=int(config["MEMORY_MIN_FREE"]),
            active_memory=active_memory,
            initial=self.algorithm.initial,
        )
        # Never use host waiters as credit for queuing more of the same
        # work. Only a different crawl can spend those freed slots.
        if blocked and available_slots:
            await self._fill_spare_slot()
        return active_snapshot_ids, min(max(0, available_slots - blocked), max(0, room)), pressure

    async def _fill_spare_slot(self):
        if not self.shared_admission or time.monotonic() < self._next_crawl_check or self.execution_interrupted():
            return
        self._next_crawl_check = time.monotonic() + RESOURCE_RECHECK_SECONDS
        pk = await sync_to_async(_spare_crawl_id)()
        if pk and not self.execution_interrupted():
            threading.Thread(target=_run_spare_crawl, args=(pk,), daemon=True, name="archivebox-crawl").start()

    def pending_snapshot_ids(self, active_snapshot_ids, slots):
        from archivebox.core.models import Snapshot

        snapshots = self.crawl.snapshot_set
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

            return ready_snapshots(pending, busy, self.algorithm, slots, self.admit_snapshot, self.crawl.pk)
        return [pk for pk, _ in self.algorithm.pending_snapshots(pending, busy, slots)]

    async def enqueue_pending_snapshots_from_projection(self) -> None:
        from abx_dl.events import CrawlStartEvent
        from abxbus.event_bus import get_current_event

        from archivebox.config.common import get_config

        if self._resource_deferred or self._scheduler_yielded:
            return
        if not isinstance(get_current_event(), CrawlStartEvent):
            return
        if await self.admission_stopped(refresh_config=True):
            return

        config = await sync_to_async(lambda: get_config(crawl=self.crawl, overrides=self.config_overrides), thread_sensitive=True)()
        configured = int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"])
        self.max_concurrent_snapshots = resource_admission.snapshot_limit(configured)

        admission = await self._snapshot_admission_capacity(config)
        if admission is None:
            return
        active_snapshot_ids, available_slots, pressure = admission
        if available_slots <= 0:
            if not active_snapshot_ids and pressure:
                # Refill's measured decision owns this scheduling turn. A
                # second sample can recover without admitting anything, making
                # the foreground runner mistake pending work for an empty queue.
                self._resource_deferred = await sync_to_async(defer_crawl_for_resources, thread_sensitive=True)(
                    self.crawl,
                    pressure_reason=pressure,
                    requeue=self._requeue_on_pressure,
                )
            return
        if self.schedule_all_crawls and await sync_to_async(_higher_priority_crawl_waiting, thread_sensitive=True)(
            str(self.crawl.id),
            active_snapshot_ids,
        ):
            # Finish every admitted capture before normal crawl cleanup. The
            # outer scheduler can then apply its existing ordering instead of
            # waiting for this crawl's entire backlog to drain. Keep the same
            # browser/session when this crawl still owns the next admission.
            self._scheduler_yielded = True
            return
        pending_snapshot_ids = await sync_to_async(self.pending_snapshot_ids, thread_sensitive=True)(active_snapshot_ids, available_slots)
        for snapshot_id in pending_snapshot_ids:
            if snapshot_id not in self.snapshot_tasks:
                await self.enqueue_snapshot(snapshot_id)
        # A short crawl can run out of URLs before its last tasks finish.
        if active_snapshot_ids and len(pending_snapshot_ids) < available_slots:
            await self._fill_spare_slot()

    def load_run_state(self, *, start_profile=None) -> list[str]:
        from django.conf import settings
        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot
        from archivebox.plugins.discovery import get_enabled_plugins
        from archivebox.machine.models import Machine, NetworkInterface, Process

        from archivebox.api.webhook_events import emit_event

        if self.crawl.status == self.crawl.StatusChoices.QUEUED:
            emit_event(self.crawl, "BEFORE_QUEUE")
            self.crawl.refresh_from_db()
        self.primary_url = self.crawl.get_urls_list()[0] if self.crawl.get_urls_list() else ""
        # Validate saved binary paths at the execution boundary, including
        # config edited since this process first registered its Machine.
        machine = Machine._sanitize_config(Machine.current())
        current_iface = NetworkInterface.current(refresh=True)
        current_process = Process.current()
        if current_process.iface_id != current_iface.id or current_process.machine_id != current_iface.machine_id:
            current_process.iface = current_iface
            current_process.machine = current_iface.machine
            current_process.save(update_fields=["iface", "machine", "modified_at"])
        from archivebox.personas.models import Persona

        self.persona = self.crawl.resolve_persona()
        self.runtime_persona = self.persona or Persona(name="Default")
        self._cookie_version = (self.runtime_persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")
        self.base_config = get_config(crawl=self.crawl, overrides=self.config_overrides)
        # The merged user payload owns auth paths and binary selections. The
        # install phase publishes resolved binaries; stale machine paths must
        # not override explicit runtime settings before that phase runs.
        env = _environment_config()
        # The collection ID identifies this database across server addresses.
        # It is not a machine setting for a hook to inherit or report back.
        self.derived_config = {
            key: value
            for key, value in (machine.config or {}).items()
            if key not in env
            and key not in RUNTIME_REPORTING_CONFIG_KEYS | {"SECRET_KEY", "_SECRET_KEY_DB", "_COLLECTION_ID"}
            and not _is_cookie_file_config_key(key)
            and (not key.endswith("_BINARY") or value == self.base_config.get(key))
        }
        # Crawl.output_dir no longer probes for pre-0.9.4 hyphenated dirs (it
        # is read by request handlers). Link one into place before writing.
        self.crawl.migrate_legacy_output_dir()
        # Crawl hooks also overwrite their own indexes. Only this machine's
        # existing upload checkpoint authorizes replacing those paths.
        if "archive_remote" in settings.STORAGES:
            from archivebox.storage.backends import archive_storage
            from archivebox.storage.workers import checkpoint_path, prepare_rerun

            if checkpoint_path(archive_storage(), self.crawl).is_file():
                prepare_rerun(self.crawl)
        self.crawl_output_dir = str(self.crawl.output_dir)
        Path(self.crawl_output_dir).mkdir(parents=True, exist_ok=True)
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
        if self.crawl.is_paused:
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
                self.crawl.snapshot_set.filter(id__in=snapshot_ids) if self.requested_plugins is None else self.crawl.snapshot_set.none()
            )
        else:
            # Within-crawl FIFO breadth-first; policy above _first_due_id.
            snapshot_ids = []
            pending = self.crawl.snapshot_set.filter(status__in=Snapshot.RUNNABLE_STATES, retry_at__lte=timezone.now()).order_by(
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
            if self.crawl.snapshot_set.exclude(status__in=[Snapshot.StatusChoices.SEALED, Snapshot.StatusChoices.PAUSED]).exists():
                return []
            created = self.create_initial_snapshots()
            snapshots = created or list(self.crawl.snapshot_set.filter(depth__in=[0, 1]).order_by("depth", "created_at", "pk"))
            snapshot_ids = [str(snapshot.id) for snapshot in snapshots]
        # Parse and deduplicate before copying browser state. An empty import
        # has no capture runtime to prepare; a large persona otherwise blocks
        # the collection scheduler just to be deleted during finalization.
        if snapshot_ids:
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
            self.max_concurrent_snapshots = resource_admission.snapshot_limit(int(self.base_config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]))
            self.algorithm = algorithm(
                self.catalog.select(self.selected_plugins),
                self.crawl.max_depth,
                self.max_concurrent_snapshots,
                self.base_config,
                start_profile,
            )
            stream_urls = self.algorithm.stream_urls
            self.process_service.stdout_filter = lambda line: stream_urls() or _stream_hook_stdout(line)
            # Standalone `run` has no supervisor starting services alongside
            # it. Wait for the selected plugins' services before firing hooks.
            if current_process.process_type == Process.TypeChoices.ORCHESTRATOR and not os.environ.get("SUPERVISOR_PROCESS_NAME"):
                from archivebox.plugins.services import ensure_plugin_services

                ensure_plugin_services(
                    self.base_config,
                    context="runner",
                    plugin_names=self.selected_plugins,
                    reason="crawl",
                )
            self.persisted_process_service.record_crawl_config(machine, self.persona, self.crawl)
            runtime = self.runtime_persona.prepare_runtime_for_crawl(
                self.crawl,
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
        return snapshot_ids

    def create_initial_snapshots(self) -> list:
        from abx_dl.orchestrator import parse_input

        if self.crawl.snapshot_set.exists():
            return []

        # Plain URL lists need no parser subprocess. Every other submitted
        # document is parsed by abx-dl and returned as discovery facts; only
        # those facts cross the ArchiveBox persistence boundary.
        parser_name = str(self.base_config.get("PARSER") or "auto").strip().lower()
        direct_urls = self.crawl.direct_urls(parser_name)
        if direct_urls:
            return self.crawl.create_discovered_snapshots(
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
            crawl=self.crawl,
            persona=self.persona,
            crawl_output_dir=self.crawl.output_dir,
        )
        if parser_name not in {"auto", "url_list"}:
            # PARSER selects input interpretation independently of the capture
            # PLUGINS selector, which may have disabled every parser hook.
            _enable_requested_plugins(runtime_config, parser_catalog)
        discovered = asyncio.run(
            parse_input(
                self.crawl.urls,
                parser_catalog,
                self.crawl.output_dir / "input",
                config=normalize_runtime_config(runtime_config),
                derived_config=normalize_runtime_config(self.derived_config),
                runtime="archivebox",
                auto_install=True,
                emit_jsonl=False,
                env_filter=filter_crawl_env,
            ),
        )
        records = [snapshot.model_dump(mode="json") for snapshot in discovered]
        created = self.crawl.create_discovered_snapshots(None, records, depth=0)
        if created:
            self.primary_url = created[0].url
        return created

    def finalize_run_state(self) -> None:
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot

        if self.runtime_persona:
            self.runtime_persona.cleanup_runtime_for_crawl(self.crawl)
        crawl = Crawl.objects.get(id=self.crawl.id)
        if crawl.status == Crawl.StatusChoices.SEALED:
            return
        if crawl.is_paused:
            return
        # An empty/deduplicated intake never started an execution lifecycle.
        # Retire that queue row without preparing a browser. For actual captures,
        # only the CrawlCompleted projector may seal, never this shutdown path.
        if not crawl.snapshot_set.exists():
            if crawl.status != Crawl.StatusChoices.SEALED:
                if crawl.status == Crawl.StatusChoices.STARTED:
                    crawl.seal()
                else:
                    crawl.update_and_requeue(
                        status=Crawl.StatusChoices.SEALED,
                        retry_at=None,
                    )
            return
        # This attempt is over. Keep the next child's deadline, including
        # server cooldowns, instead of leaving the parent's processing lease.
        remaining = crawl.snapshot_set.filter(status__in=Snapshot.OPEN_STATES)
        next_retry = remaining.order_by("retry_at").values_list("retry_at", flat=True).first()
        crawl.safe_update(
            {"status": Crawl.StatusChoices.QUEUED, "retry_at": next_retry or timezone.now()},
            extra_filter={"status": crawl.status, "retry_at": crawl.retry_at},
            refresh=False,
        )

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
            _set_plugin_cache(snapshot, config, create_outputs=create_outputs)
            normalized_config = normalize_runtime_config(config)
            configured_plugins = parse_plugin_selection(normalized_config.get("PLUGINS"))
            selected_plugin_names = set(self.catalog.select(configured_plugins)) if configured_plugins is not None else None
            if selected_plugin_names is not None:
                for plugin_name, enabled_key in _plugin_enabled_config_keys().items():
                    normalized_config.setdefault(enabled_key, plugin_name in selected_plugin_names)
            share = (
                self.shared_files
                and normalized_config.get("HASHES_ENABLED")
                and (selected_plugin_names is None or "hashes" in selected_plugin_names)
            )
            normalized_config["CACHE_CANDIDATES"] = json.dumps(
                snapshot.cache_candidates(shared=bool(share), config=config) if create_outputs else [],
            )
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
        from abx_dl.events import CrawlCompletedEvent, CrawlEvent, InstallEvent, MachineEvent, slow_warning_timeout
        from abx_dl.services.crawl_lifecycle_service import CrawlLifecycleService
        from abx_dl.services import PluginBinariesService
        from abx_dl.services.binary_service import PluginBinaryEnvService
        from abx_dl.orchestrator import compute_install_phase_timeout, compute_phase_timeout, get_install_plugins

        # The algorithm is chosen once when the crawl is loaded. Its callbacks
        # must use that same instance throughout setup and admission.
        algorithm = self.algorithm
        assert algorithm is not None
        # Startup already has one resource slot. Reserve its URL before
        # installing plugins or launching Chrome: a peer may have received
        # Retry-After for every remaining host on this network.
        first = []
        if self.initial_snapshot_ids is None and self.admit_snapshot:
            first = await sync_to_async(self.pending_snapshot_ids)([], 1)
            if not first:
                return
            root_snapshot_id = str(first[0])
        snapshot = await self.load_snapshot_payload(root_snapshot_id, prepare=False)
        config = normalize_runtime_config(snapshot["config"])
        derived_config = normalize_runtime_config(self.derived_config)
        output_dir = Path(self.crawl_output_dir)
        plugins = self.catalog.select(self.selected_plugins)
        if algorithm.parallel and self._observed_snapshot_cost is None:
            # Include the runner's footprint before admitting parallel producers.
            self._observed_snapshot_cost = await asyncio.to_thread(resource_admission.process_tree_memory)
        config["ABX_RUNTIME"] = "archivebox"
        if self.requested_plugins is not None:
            _enable_requested_plugins(config, plugins)
        elif self.setup_plugins:
            _enable_requested_plugins(config, self.catalog.select(sorted(self.setup_plugins)))
        setup_hooks = plugins.hooks("CrawlSetup")
        abx_snapshot = AbxSnapshot(
            id=snapshot["id"],
            url=snapshot["url"],
            depth=int(snapshot["depth"]),
            crawl_id=str(self.crawl.id),
        )
        crawl_setup_phase_timeout = compute_phase_timeout(setup_hooks, config)
        max_snapshot_count = max(1, int(config.get("CRAWL_MAX_URLS") or len(snapshot_ids) or 1))
        snapshot_phase_timeout = snapshot_attempt_timeout(plugins, config)
        all_snapshots_phase_timeout = snapshot_phase_timeout * max_snapshot_count
        crawl_cleanup_phase_timeout = crawl_setup_phase_timeout
        crawl_lifecycle_timeout = (
            crawl_setup_phase_timeout
            + all_snapshots_phase_timeout
            + crawl_cleanup_phase_timeout
            + CrawlCompletedEvent.model_fields["event_timeout"].default
            + 30.0
        )
        await self.bus.emit(MachineEvent(config=config, config_type="user")).now()
        if derived_config:
            await self.bus.emit(MachineEvent(config=derived_config, config_type="derived")).now()
        install_plugins = get_install_plugins(plugins) if plugins else []

        async def finish_setup(selected):
            if plugins:
                await install(selected)
            if self._profile_copy is not None:
                await asyncio.shield(asyncio.wrap_future(self._profile_copy))

        binaries = None
        if plugins:
            PluginBinaryEnvService(self.bus, catalog=plugins)
            binaries = PluginBinariesService(
                self.bus,
                catalog=plugins,
                auto_install=True,
                install_plugins=install_plugins,
                output_dir=output_dir,
                snapshot=abx_snapshot,
                abort_requested=self.hook_abort_requested,
                # A broken optional extractor must not restart the entire crawl.
                continue_on_binary_error=True,
            )

        async def install(selected):
            if binaries is None:
                return
            binaries.install_plugins = selected
            install_timeout = compute_install_phase_timeout(selected, config)
            await _run_event_now(
                self.bus.emit(
                    InstallEvent(
                        url=snapshot["url"],
                        snapshot_id=snapshot["id"],
                        output_dir=str(output_dir),
                        event_timeout=install_timeout,
                        event_handler_slow_timeout=slow_warning_timeout(install_timeout),
                    ),
                ),
                install_timeout,
            )

        crawl_service = await algorithm.crawl_service(install_plugins, setup_hooks, install, finish_setup)
        crawl_service(
            self.bus,
            url=snapshot["url"],
            snapshot=abx_snapshot,
            output_dir=output_dir,
            catalog=plugins,
            abort_requested=self.hook_abort_requested,
        )

        async def run_snapshots(event: CrawlStartEvent) -> None:
            self.root_crawl_start_event_id = event.event_id
            scheduling_error: BaseException | None = None
            try:
                if self.initial_snapshot_ids is not None:
                    next_snapshot = 0
                    minimum_free = int(self.base_config["MEMORY_MIN_FREE"])

                    async def enqueue_explicit_batch(slots: int) -> bool:
                        nonlocal next_snapshot
                        for snapshot_id in snapshot_ids[next_snapshot : next_snapshot + slots]:
                            if await self.admission_stopped():
                                return False
                            await self.enqueue_snapshot(snapshot_id)
                            if self._resource_deferred:
                                break
                            next_snapshot += 1
                        return True

                    async def refill_explicit() -> None:
                        # While a capture is active, admit only the remaining
                        # explicit IDs; never switch to the collection projection.
                        if (
                            next_snapshot >= len(snapshot_ids)
                            or not self.snapshot_tasks
                            or self._resource_deferred
                            or self._scheduler_yielded
                        ):
                            return
                        admission = await self._snapshot_admission_capacity(self.base_config)
                        # Lease renewal can cancel an active task before its
                        # cleanup has finished or the wait loop has observed it.
                        if admission is None or any(task.cancelling() for task in self.snapshot_tasks.values()):
                            return
                        _, slots, _ = admission
                        await enqueue_explicit_batch(slots)

                    while next_snapshot < len(snapshot_ids):
                        slots = resource_admission.additional_snapshot_slots(
                            self.max_concurrent_snapshots,
                            0,
                            self._observed_snapshot_cost,
                            crawl_id=str(self.crawl.id),
                            initial=algorithm.initial,
                            minimum_free=minimum_free,
                        )
                        if self._initial_snapshot_admitted:
                            # Startup and its first snapshot already passed the same
                            # admission before allocating the crawl browser.
                            slots = max(1, slots)
                        if not slots:
                            if not await self.wait_for_resource_admission():
                                return
                            continue
                        if not await enqueue_explicit_batch(slots):
                            return
                        if not await self.wait_for_snapshot_tasks(refill=refill_explicit) or self._resource_deferred:
                            return
                else:
                    other = _other_crawl_slots(self.crawl.pk) if self.shared_admission else 0
                    slots = resource_admission.additional_snapshot_slots(
                        self.max_concurrent_snapshots,
                        other,
                        self._observed_snapshot_cost,
                        crawl_id=str(self.crawl.id),
                        initial=algorithm.initial,
                        minimum_free=int(self.base_config["MEMORY_MIN_FREE"]),
                    )
                    if self._initial_snapshot_admitted:
                        slots = max(1, slots)
                    if first:
                        # Admission consumes quota. Count the reserved URL once,
                        # then fill the remaining slots using post-setup capacity.
                        batch = first
                        if slots > 1:
                            batch = first + await sync_to_async(self.pending_snapshot_ids)(first, slots - 1)
                    else:
                        batch = await algorithm.first_batch(snapshot_ids, slots, sync_to_async(self.pending_snapshot_ids))
                    for snapshot_id in batch:
                        if await self.admission_stopped():
                            break
                        await self.enqueue_snapshot(snapshot_id)
                    await self.wait_for_snapshot_tasks()

            except BaseException as error:
                scheduling_error = error
                raise
            finally:
                # Pausing admission must still settle already admitted tasks;
                # this is a scheduler barrier, not a terminal-state decision.
                try:
                    await self.drain_snapshot_tasks()
                except BaseException as drain_error:
                    if scheduling_error is None:
                        raise
                    scheduling_error.add_note(f"Snapshot tasks also failed: {drain_error}")

        # abx-dl owns phase ordering and completion. ArchiveBox supplies only
        # queue admission and waits for those admitted snapshots to settle.
        CrawlLifecycleService(
            self.bus,
            url=snapshot["url"],
            snapshot=abx_snapshot,
            output_dir=output_dir,
            crawl_setup_phase_timeout=crawl_setup_phase_timeout,
            snapshot_phase_timeout=all_snapshots_phase_timeout,
            crawl_cleanup_phase_timeout=crawl_cleanup_phase_timeout,
            abort_requested=self.hook_abort_requested,
            run_snapshots=run_snapshots,
        )

        crawl_event = CrawlEvent(
            url=snapshot["url"],
            snapshot_id=snapshot["id"],
            output_dir=str(output_dir),
            event_timeout=crawl_lifecycle_timeout,
            event_handler_timeout=crawl_lifecycle_timeout + 30.0,
            event_handler_slow_timeout=slow_warning_timeout(crawl_lifecycle_timeout),
        )
        self.root_crawl_event_id = crawl_event.event_id
        from archivebox.misc.db import is_postgres
        from archivebox.progressmonitor.frames import serve_frames
        from archivebox.progressmonitor.metrics import publish_crawl_usage

        # Workers on other hosts cannot see this runner's temporary frames.
        # A preview is optional and must never hold up capture or shutdown.
        frames = None
        if is_postgres() and "chrome_screencast" in plugins:
            assert isinstance(self.base_config, ArchiveBoxBaseConfig)
            frames = asyncio.create_task(serve_frames(self.crawl.pk, self.results.previews, self.base_config.TMP_DIR))
        usage = asyncio.create_task(publish_crawl_usage(str(self.crawl.pk), self.persisted_process_service.running_hooks, self.base_config))
        cancel_watcher = self._cancel_watcher = asyncio.create_task(self.watch_for_cancelled_crawl(crawl_event))
        try:
            await _run_event_now(self.bus.emit(crawl_event), None)
        finally:
            cancel_watcher.cancel()
            usage.cancel()
            if frames:
                frames.cancel()
                await asyncio.gather(frames, return_exceptions=True)
            await asyncio.gather(cancel_watcher, usage, return_exceptions=True)
            self._cancel_watcher = None
        if await self.crawl_is_cancelled():
            self._skip_wait_until_idle = True
            return

    async def run_snapshot(self, snapshot_id: str, crawl_start_event: CrawlStartEvent | None = None) -> None:
        from abx_dl.models import Snapshot as AbxSnapshot
        from abx_dl.events import (
            CrawlStartEvent,
            MachineEvent,
            SnapshotCompletedEvent,
            SnapshotEvent,
            slow_warning_timeout,
        )
        from abx_dl.config import GlobalConfig, RuntimeConfig
        from abxbus.event_bus import get_current_event
        from archivebox.core.models import Snapshot

        # Both explicit and projected batches reserve room via capacity().
        # A second semaphore frozen at startup strands later increases.
        async with _runner_db_context(snapshot=True):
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
            output_dir = Path(snapshot["output_dir"])
            plugins = self.catalog.select(snapshot_selected_plugins) if snapshot_selected_plugins is not None else self.catalog
            if self.requested_plugins is not None or snapshot["retry_plugins"]:
                _enable_requested_plugins(config, plugins)
            # PERMISSIONS config is a default. The stored access decision is
            # independent and can always veto disclosure to a public service.
            if "PERMISSIONS" not in _environment_config():
                config["PERMISSIONS"] = snapshot["permissions"]
            if snapshot["permissions"] != "public" or config["PERMISSIONS"] != "public":
                config["ARCHIVEDOTORG_ENABLED"] = False
            abx_snapshot = AbxSnapshot(
                id=snapshot["id"],
                url=snapshot["url"],
                depth=int(snapshot["depth"]),
                crawl_id=str(self.crawl.id),
            )
            config["ABX_RUNTIME"] = "archivebox"
            snapshot_phase_timeout = snapshot_attempt_timeout(plugins, config)
            # Shared setup reads the crawl's MachineEvents. Each overlapping
            # snapshot already has its own injected RuntimeConfig and must
            # not replace the crawl's persona or enabled plugin selection.
            assert self.algorithm is not None
            setup = self.algorithm.setup
            publish_config = setup is None or setup.done()
            user_config_event = MachineEvent(config=config, config_type="user")
            user_config_event.event_parent_id = crawl_start_event.event_id
            if publish_config:
                await self.bus.emit(user_config_event).now()
            derived_config_event = None
            if derived_config and publish_config:
                derived_config_event = MachineEvent(config=derived_config, config_type="derived")
                derived_config_event.event_parent_id = crawl_start_event.event_id
                await self.bus.emit(derived_config_event).now()

            async def snapshot_abort_requested() -> bool:
                return snapshot_id in self._stopping_snapshot_ids or await self.hook_abort_requested()

            async def prepare_snapshot(event: SnapshotEvent) -> None:
                if snapshot_id in self._stopping_snapshot_ids:
                    return
                # Preparation is part of the attempt, not a preflight outside
                # its failure boundary. abx-dl sees this consumer's exception
                # and ends the attempt through its ordinary cleanup/completion.
                prepared = await asyncio.to_thread(snapshot["_prepare"])
                config.clear()
                config.update(normalize_runtime_config(prepared["config"]))
                config["ABX_RUNTIME"] = "archivebox"
                if self.requested_plugins is not None or snapshot["retry_plugins"]:
                    _enable_requested_plugins(config, plugins)
                if "PERMISSIONS" not in _environment_config():
                    config["PERMISSIONS"] = prepared["permissions"]
                if prepared["permissions"] != "public" or config["PERMISSIONS"] != "public":
                    config["ARCHIVEDOTORG_ENABLED"] = False
                snapshot_service.config = RuntimeConfig(user=GlobalConfig(**config), derived=derived_config)
                if publish_config:
                    await self.bus.emit(MachineEvent(config=config, config_type="user")).now()

                def publish_input():
                    from django.db import close_old_connections

                    try:
                        prepared["_snapshot"].refresh_from_db()
                        prepared["_snapshot"].reconcile_filesystem_links()
                        prepared["_snapshot"].write_index_jsonl(output_dir=output_dir)
                    finally:
                        close_old_connections()

                from archivebox.services.snapshot_preview import SnapshotPreview

                preview = self.results.previews[snapshot_id] = SnapshotPreview(snapshot_service)
                await preview.start(snapshot_service)
                await asyncio.to_thread(publish_input)

            snapshot_service = self.algorithm.snapshot_service(
                self.bus,
                url=snapshot["url"],
                snapshot=abx_snapshot,
                output_dir=output_dir,
                catalog=plugins,
                config=RuntimeConfig(user=GlobalConfig(**config), derived=derived_config),
                snapshot_phase_timeout=snapshot_phase_timeout,
                snapshot_cleanup_phase_timeout=snapshot_phase_timeout,
                abort_requested=snapshot_abort_requested,
            )

            # The publisher validates all retained files after cleanup.
            # Hook events need only new input markers and explicitly named
            # outputs for live progress and early discovery.
            snapshot_service.defer_output_scan = True
            self.snapshot_service.attach(snapshot_service, prepare_snapshot)
            snapshot_event = None
            projected = False
            try:
                if snapshot_id in self._stopping_snapshot_ids:
                    return
                snapshot_event = SnapshotEvent(
                    url=snapshot["url"],
                    snapshot_id=snapshot["id"],
                    output_dir=str(output_dir),
                    depth=int(snapshot["depth"]),
                    event_timeout=snapshot_phase_timeout,
                    event_handler_timeout=snapshot_phase_timeout,
                    event_handler_slow_timeout=slow_warning_timeout(snapshot_phase_timeout),
                )
                snapshot_event.event_parent_id = crawl_start_event.event_id
                self._snapshot_events[snapshot_id] = snapshot_event
                emitted_snapshot_event = self.bus.emit(snapshot_event)
                await emitted_snapshot_event.now(timeout=snapshot_phase_timeout)
                await emitted_snapshot_event.wait(timeout=snapshot_phase_timeout)
                # A takeover has no terminal fact: the replacement restarts
                # the whole attempt. Waiting for completion here would turn
                # an intentional interruption into a full phase-timeout stall.
                if self.execution_interrupted():
                    return
                completed_snapshot = await self.bus.find(
                    SnapshotCompletedEvent,
                    child_of=emitted_snapshot_event,
                    past=True,
                    future=False,
                )
                if completed_snapshot is None:
                    await emitted_snapshot_event.event_results_list()
                    raise RuntimeError(f"Snapshot {snapshot_id} did not complete")
                await completed_snapshot.wait(timeout=snapshot_phase_timeout)
                await completed_snapshot.event_results_list()
                # A handled preparation failure remains on the phase event for
                # diagnostics. Its awaited terminal error is authoritative; the
                # generic crawl owner reports it after independent work settles.
                if not completed_snapshot.error:
                    await emitted_snapshot_event.event_results_list()
                projected = True
                if self.execution_interrupted():
                    return
                if not completed_snapshot.error and config.get("HASHES_COLLECTION_DEDUP") is True:
                    from archivebox.core.collection_dedupe import deduplicate_sealed

                    await asyncio.to_thread(deduplicate_sealed, snapshot_id)
                if self.process_discovered_snapshots_inline:
                    # Cleanup already projected discovery. Re-reading those
                    # remote files here would duplicate work after completion.
                    await self.enqueue_pending_snapshots_from_projection()

            finally:
                if preview := self.results.previews.pop(snapshot_id, None):
                    preview.close()
                self.snapshot_service.detach(snapshot_service)
                # Projection and snapshot cleanup have finished. Historical
                # capture results now live in the database; only active work
                # needs its event ancestry available to abx-dl.
                expired: list[BaseEvent] = [snapshot_event, user_config_event] if projected and snapshot_event is not None else []
                if projected and derived_config_event is not None:
                    expired.append(derived_config_event)
                if projected and snapshot_event is not None:
                    expired.extend(await self.bus.filter("*", child_of=snapshot_event, past=True, future=False))
                for event in expired:
                    event.event_ttl = 0


def run_crawl(
    crawl_id: str,
    *,
    snapshot_ids: Sequence[str | UUID] | None = None,
    selected_plugins: list[str] | None = None,
    process_discovered_snapshots_inline: bool = True,
    show_progress: bool = True,
    interactive_interrupts: bool = False,
    config_overrides: dict[str, Any] | None = None,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
    claimed_snapshot: tuple[str, str, datetime] | None = None,
    on_admission: Callable[[], None] | None = None,
) -> None:
    with crawl_lifecycle_lock(crawl_id, capture=True):
        _run_crawl_locked(
            crawl_id,
            snapshot_ids=snapshot_ids,
            selected_plugins=selected_plugins,
            process_discovered_snapshots_inline=process_discovered_snapshots_inline,
            show_progress=show_progress,
            interactive_interrupts=interactive_interrupts,
            config_overrides=config_overrides,
            schedule_all_crawls=schedule_all_crawls,
            wait_for_resources=wait_for_resources,
            claimed_snapshot=claimed_snapshot,
            on_admission=on_admission,
        )


def _run_crawl_locked(
    crawl_id: str,
    *,
    snapshot_ids: Sequence[str | UUID] | None = None,
    selected_plugins: list[str] | None = None,
    process_discovered_snapshots_inline: bool = True,
    show_progress: bool = True,
    interactive_interrupts: bool = False,
    config_overrides: dict[str, Any] | None = None,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
    claimed_snapshot: tuple[str, str, datetime] | None = None,
    on_admission: Callable[[], None] | None = None,
) -> None:
    from archivebox.crawls.models import Crawl
    from django.conf import settings
    from django.db import close_old_connections

    def run_in_current_thread() -> None:
        close_old_connections()
        try:
            # The crawl ID is known before the bus loads its execution state.
            # Keep its setup SQL and native events under the same crawl boundary.
            with plugin_operation(
                "CrawlRunner.run",
                normalize_runtime_config(settings.CONFIG),
                attributes={**current_process_attributes(), "crawl.id": str(crawl_id)},
            ):
                raise_if_shutdown_requested()
                crawl = Crawl.objects.get(id=crawl_id)
                runner = CrawlRunner(
                    crawl,
                    snapshot_ids=snapshot_ids,
                    selected_plugins=selected_plugins,
                    process_discovered_snapshots_inline=process_discovered_snapshots_inline,
                    show_progress=show_progress,
                    interactive_interrupts=interactive_interrupts,
                    config_overrides=config_overrides,
                    schedule_all_crawls=schedule_all_crawls,
                    wait_for_resources=wait_for_resources,
                    claimed_snapshot=claimed_snapshot,
                    on_admission=on_admission,
                )
                if runner.shared_admission:
                    _daemon_slots[runner.crawl.pk] = 1
                try:
                    asyncio.run(runner.run())
                finally:
                    if runner.shared_admission:
                        _daemon_slots.pop(runner.crawl.pk, None)
            if runner._resource_deferred and wait_for_resources and schedule_all_crawls:
                # The foreground collection loop reconsiders priority after
                # cleanup; a daemon leaves the retry time to its scheduler.
                time.sleep(RESOURCE_RECHECK_SECONDS)
        finally:
            close_old_connections()

    if threading.current_thread() is threading.main_thread():
        run_in_current_thread()
        return

    errors: list[BaseException] = []

    def run_in_worker_thread() -> None:
        try:
            run_in_current_thread()
        except BaseException as err:
            errors.append(err)

    # Carry lifecycle ownership into the worker and its sync_to_async calls so
    # post-event webhooks can wait for the caller to release the crawl lock.
    context = contextvars.copy_context()
    worker = threading.Thread(target=lambda: context.run(run_in_worker_thread), name=f"archivebox-crawl-{crawl_id}")
    worker.start()
    worker.join()
    if errors:
        raise errors[0]


async def _run_binary(binary_id: str) -> None:
    from archivebox.services.binary_service import ArchiveBoxBinaryService
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.events import MachineEvent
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
    await bus.emit(MachineEvent(config=config, config_type="user")).now()
    if derived_config:
        await bus.emit(MachineEvent(config=derived_config, config_type="derived")).now()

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
    has_pending_plugin_run = bool((snapshot.config or {}).get("RETRY_PLUGINS"))
    if snapshot.is_paused:
        from archivebox.workers.models import RETRY_AT_MAX

        next_retry_at = RETRY_AT_MAX
    elif snapshot.status == Snapshot.StatusChoices.SEALED and has_pending_plugin_run:
        next_retry_at = current_retry_at
    elif snapshot.status in Snapshot.OPEN_STATES:
        next_retry_at = timezone.now()
    else:
        next_retry_at = None
    migrating = snapshot.fs_migration_needed
    if migrating:
        snapshot.migrate_filesystem_to_current_version()
    updated = snapshot.safe_update(
        {"retry_at": next_retry_at},
        extra_filter={
            "status": snapshot.status,
            "retry_at": current_retry_at,
        },
    )
    # Release the maintenance claim even on a cold node. Writing a new index
    # there would make an absent capture look like a complete local archive.
    if not updated or snapshot.fs_migration_needed:
        return False
    # The migration already carried the original manifest forward. Only
    # ordinary maintenance or an unindexed tree needs a new projection.
    if not migrating or not ((output_dir or snapshot.output_dir) / CONSTANTS.JSONL_INDEX_FILENAME).is_file():
        snapshot.write_index_jsonl(output_dir=output_dir)
    return True


def defer_crawl_for_resources(
    crawl,
    *,
    excluded_snapshot_ids=(),
    active_snapshots: int | None = None,
    required_memory: int | None = None,
    config_overrides=None,
    claimed_snapshot: tuple[str, str, datetime] | None = None,
    requeue: bool = True,
    pressure_reason: str | None = None,
) -> bool:
    """Leave extraction durable; never delay cancellation or final cleanup."""
    from archivebox.core.models import Snapshot
    from archivebox.config.common import get_config

    if crawl.status not in (crawl.StatusChoices.QUEUED, crawl.StatusChoices.STARTED):
        return False
    reason = pressure_reason
    if reason is None:
        if required_memory is None:
            required_memory = snapshot_memory_requirement(
                resource_admission.observed_snapshot_cost or 0,
                active=bool(excluded_snapshot_ids),
            )
        reason = resource_admission.resource_pressure(
            active_snapshots=len(excluded_snapshot_ids) if active_snapshots is None else active_snapshots,
            required_memory=required_memory,
            minimum_free=int(get_config(crawl=crawl, overrides=config_overrides)["MEMORY_MIN_FREE"]),
        )
    if reason is None:
        return False
    io_stall = resource_admission.io_stall_diagnostic if "io stalls" in reason.split(", ") else ""
    pending = crawl.snapshot_set.filter(status__in=Snapshot.RUNNABLE_STATES).exclude(id__in=excluded_snapshot_ids)
    if crawl.snapshot_set.exists() and not pending.exists():
        return False
    logging.getLogger(__name__).warning(
        "Capture admission deferred for crawl %s: %s",
        crawl.id,
        f"{reason}; {io_stall}" if io_stall else reason,
    )
    if not requeue:
        # The foreground runner still owns this crawl. Moving its due work
        # into the future can make the queue look empty as soon as pressure clears.
        return True
    now = timezone.now()
    retry_at = now + timedelta(seconds=RESOURCE_RECHECK_SECONDS)
    # Conditional short updates cannot resurrect a concurrent pause/cancel.
    type(crawl).objects.filter(id=crawl.id, status__in=[crawl.StatusChoices.QUEUED, crawl.StatusChoices.STARTED]).update(
        retry_at=retry_at,
        modified_at=now,
    )
    pending.filter(retry_at__lte=now).update(retry_at=retry_at, modified_at=now)
    if claimed_snapshot is not None:
        # Initial admission started no hook. Release only this scheduler claim,
        # not another live owner, changed lease, or concurrently paused row.
        snapshot_id, status, owned_retry_at = claimed_snapshot
        pending.filter(pk=snapshot_id, status=status, retry_at=owned_retry_at).update(retry_at=retry_at, modified_at=now)
    return True


def run_due_crawl(
    crawl,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    with crawl_lifecycle_lock(str(crawl.id), blocking=False, capture=True) as claimed:
        if not claimed:
            return False
        return _run_due_crawl_locked(
            crawl,
            lock_seconds=lock_seconds,
            interactive_interrupts=interactive_interrupts,
            schedule_all_crawls=schedule_all_crawls,
            wait_for_resources=wait_for_resources,
        )


def _run_due_crawl_locked(
    crawl,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    try:
        crawl.refresh_from_db(fields=["status", "retry_at", "modified_at"])
    except type(crawl).DoesNotExist:
        return False

    if crawl.is_paused:
        _runner_console_line(crawl=crawl, status="PAUSED")
        return True
    if crawl.status in (crawl.StatusChoices.QUEUED, crawl.StatusChoices.STARTED):
        from archivebox.core.models import Snapshot

        now = timezone.now()
        snapshot_count = crawl.snapshot_set.count()
        due_active_snapshots = crawl.snapshot_set.filter(
            status__in=Snapshot.RUNNABLE_STATES,
            retry_at__lte=now,
        ).exists()
        if snapshot_count and due_active_snapshots:
            # Child Snapshot rows own active work. Do not rewrite the parent
            # row unless it is still the same STARTED row we selected; this
            # avoids hot-looping on the parent while child work is ready without
            # resurrecting a user cancellation that sealed the crawl after
            # selection.
            if crawl.status != crawl.StatusChoices.STARTED:
                return False
            return crawl.safe_update(
                {
                    "status": crawl.StatusChoices.STARTED,
                    "retry_at": now + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
                    "modified_at": now,
                },
                refresh=False,
                extra_filter={"status": crawl.StatusChoices.STARTED},
            )
        if snapshot_count and not due_active_snapshots:
            if crawl.is_finished():
                # With no live crawl owner (the lifecycle lock is held here),
                # this retires its aggregate queue row after an interrupted
                # runner already finished every child. It does not reconstruct
                # a lost CrawlCompleted fact or resume/re-execute sealed captures.
                if not crawl.claim_processing_lock(lock_seconds=lock_seconds):
                    return False
                crawl.refresh_from_db()
                crawl.advance_lifecycle()
                return True

            # retry_at is the only queue/ownership signal the runner sees.
            # Clearing it on an unfinished crawl hides the row forever, so keep
            # future snapshots scheduled and repair NULL queued child locks here.
            unlocked_children = crawl.snapshot_set.filter(
                status=Snapshot.StatusChoices.QUEUED,
                retry_at__isnull=True,
            ).update(
                retry_at=now,
                modified_at=now,
            )
            if unlocked_children:
                crawl.update_and_requeue(status=crawl.StatusChoices.STARTED, retry_at=now)
                return True

            next_snapshot_retry = (
                crawl.snapshot_set.filter(
                    status__in=Snapshot.OPEN_STATES,
                    retry_at__gt=now,
                )
                .order_by("retry_at", "created_at")
                .values_list("retry_at", flat=True)
                .first()
            )
            crawl.update_and_requeue(
                status=crawl.StatusChoices.STARTED,
                retry_at=next_snapshot_retry or now + timedelta(seconds=10),
            )
            return True
        if not crawl.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        crawl.refresh_from_db()
        if crawl.status == crawl.StatusChoices.STARTED and crawl.is_finished():
            crawl.advance_lifecycle()
            return True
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


def run_due_snapshot(
    snapshot,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    runtime_config=None,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    with crawl_lifecycle_lock(str(snapshot.crawl_id), blocking=False, capture=True) as claimed:
        if not claimed:
            return False
        return _run_due_snapshot_locked(
            snapshot,
            lock_seconds=lock_seconds,
            interactive_interrupts=interactive_interrupts,
            runtime_config=runtime_config,
            schedule_all_crawls=schedule_all_crawls,
            wait_for_resources=wait_for_resources,
        )


def _run_due_snapshot_locked(
    snapshot,
    *,
    lock_seconds: int,
    interactive_interrupts: bool = False,
    runtime_config=None,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    from archivebox.core.models import Snapshot

    try:
        snapshot = Snapshot.objects.get(pk=snapshot.pk)
    except Snapshot.DoesNotExist:
        return False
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
        snapshot.refresh_from_db()
        owned_retry_at = snapshot.retry_at
        snapshot.finalize_completed_upload_results()
        if snapshot.fs_migration_needed:
            snapshot.migrate_filesystem_to_current_version()
        snapshot.refresh_from_db()
        if snapshot.status != Snapshot.StatusChoices.SEALED or snapshot.retry_at != owned_retry_at:
            return True
        # Older versions left pending extractions sealed. Put those requests
        # back on the normal queue when their existing schedule comes due.
        if plugins := snapshot.config.get("RETRY_PLUGINS"):
            return snapshot.schedule_plugin_run(plugins)
        return run_snapshot_maintenance(str(snapshot.id))

    from archivebox.config.common import get_config
    from archivebox.plugins.discovery import get_enabled_plugins

    config = get_config(crawl=snapshot.crawl, persona=snapshot.crawl.resolve_persona())
    # The effective catalog includes required dependencies, unlike the raw
    # selector. Plan shared-browser lifecycle from the same flags as hooks.
    chrome_selected = "chrome" in get_enabled_plugins(config=config)
    from archivebox.crawls.base_algorithm import snapshot_admission

    if (
        uses_crawl_claims()
        or snapshot_admission(config)
        or (chrome_selected and str(config.get("CHROME_ISOLATION") or "crawl").lower() == "crawl")
    ):
        # The due Snapshot is only the scheduler's admission signal. Running
        # it as an explicit one-snapshot CrawlRunner tears down CrawlSetup after
        # every URL, even though crawl isolation owns one browser for the whole
        # crawl. The crawl lifecycle lock already serializes all of its child
        # work, so let one runner drain the due siblings and discoveries.
        if any(
            process.is_running
            for process in cast(PagedQuerySet, snapshot.process_set.filter(status="running").order_by("pk")).paged_iterator(chunk_size=100)
        ):
            snapshot.update_and_requeue(retry_at=timezone.now() + timedelta(seconds=lock_seconds))
            return True
        if snapshot.fs_migration_needed:
            # Crawl isolation bypasses the per-Snapshot path below, so migrate
            # this admitted Snapshot before the CrawlRunner derives its output
            # directory. Claim the Snapshot as well as holding the lifecycle
            # lock: maintenance-only workers use the Snapshot lease directly.
            if not snapshot.claim_processing_lock(lock_seconds=lock_seconds):
                return False
            snapshot.refresh_from_db()
            claimed_status = snapshot.status
            claimed_retry_at = snapshot.retry_at
            if snapshot.fs_migration_needed:
                snapshot.migrate_filesystem_to_current_version()
            if not snapshot.safe_update(
                {"retry_at": timezone.now()},
                refresh=True,
                extra_filter={"status": claimed_status, "retry_at": claimed_retry_at},
            ):
                return False
        # The crawl owner drains all siblings even without Chrome. A
        # future parent retry can coexist with due children after a restart.
        if not uses_crawl_claims() and not snapshot.crawl.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        _run_crawl_locked(
            str(snapshot.crawl_id),
            on_admission=partial(_runner_console_line, crawl=snapshot.crawl),
            process_discovered_snapshots_inline=True,
            interactive_interrupts=interactive_interrupts,
            schedule_all_crawls=schedule_all_crawls,
            wait_for_resources=wait_for_resources,
        )
        return True

    if not snapshot.claim_processing_lock(lock_seconds=lock_seconds):
        return False
    snapshot.refresh_from_db()
    if any(
        process.is_running
        for process in cast(PagedQuerySet, snapshot.process_set.filter(status="running").order_by("pk")).paged_iterator(chunk_size=100)
    ):
        # The Snapshot lease may have expired while an abx-dl hook process is
        # still alive. Preserve the snapshot-level ownership boundary and do
        # not launch a second sequence; ArchiveResult status is irrelevant.
        snapshot.update_and_requeue(retry_at=timezone.now() + timedelta(seconds=lock_seconds))
        return True
    if snapshot.fs_migration_needed:
        # Migrate before abx-dl writes new hook outputs. The claimed Snapshot
        # lease remains in place and the idempotent migration persists its
        # indexed fs_version marker only after copy/verification/cleanup.
        snapshot.migrate_filesystem_to_current_version()
        snapshot.refresh_from_db()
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


def run_due_binary(binary, *, lock_seconds: int) -> bool:
    from archivebox.crawls.locks import binary_lifecycle_lock

    with binary_lifecycle_lock(str(binary.id)):
        binary.refresh_from_db()
        if binary.status == binary.StatusChoices.INSTALLED:
            return True
        if not binary.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        run_binary(str(binary.id))
    return True


async def _run_install(plugin_names: list[str] | None = None) -> None:
    from abx_dl.models import Snapshot as AbxSnapshot
    from archivebox.services.binary_service import ArchiveBoxBinaryService
    from abxpkg.binary_service import BinaryService
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.events import InstallEvent, MachineEvent, slow_warning_timeout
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
                    await bus.emit(MachineEvent(config=install_config, config_type="user")).now()
                    if derived_config:
                        await bus.emit(MachineEvent(config=derived_config, config_type="derived")).now()
                    install_event = bus.emit(
                        InstallEvent(
                            url="",
                            snapshot_id=install_snapshot.id,
                            output_dir=str(output_dir),
                            event_timeout=install_timeout,
                            event_handler_slow_timeout=slow_warning_timeout(install_timeout),
                        ),
                    )
                    await install_event.now(timeout=install_timeout)
                    await install_event.wait(timeout=install_timeout)
                    await install_event.event_results_list()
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


# Scheduling policy (run_pending_crawls and _higher_priority_crawl_waiting
# must agree on it, and CrawlRunner applies the within-crawl part):
# Two forces are balanced: adding a URL is a human-guided UI action that must
# respond instantly, while old backlog must still be captured before its
# content goes down or expires.
# - Newest-first gives immediate feedback on new submissions. Additional
#   shared runners prefer oldest or random crawls (see preferred_crawl_id).
# - Recovery requeues interrupted captures at the current time so they
#   can compete with new submissions.
# - The remaining passes drain oldest-first. An interrupted snapshot always
#   runs from scratch and plugins overwrite their own outputs in place.
# - Within one crawl, snapshots run FIFO breadth-first by (depth, created_at,
#   pk) so seeds finish before discovered links and ties stay deterministic.
# Accepted tradeoff: a continuous stream of new submissions can delay older
# queued crawls indefinitely.
def _first_due_id(queryset, *, newest_first: bool = False):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.crawls.affinity import matches_current_machine
    from archivebox.crawls.base_algorithm import deferred_crawls

    ordering = ("-retry_at", "-created_at") if newest_first else ("retry_at", "created_at")
    due = queryset.model.objects.filter(retry_at__lte=timezone.now())
    if deferred_crawls and queryset.model in (Snapshot, Crawl):
        now = time.time()
        for pk, until in list(deferred_crawls.items()):
            if until <= now:
                deferred_crawls.pop(pk, None)
        if deferred_crawls:
            due = due.exclude(crawl_id__in=deferred_crawls) if queryset.model is Snapshot else due.exclude(pk__in=deferred_crawls)
    # Skip a busy crawl before LIMIT even when it owns thousands of due
    # siblings. The short claim transaction rechecks after selection.
    if queryset.model is Snapshot:
        due = due.exclude(crawl_id__in=owned_crawl_ids())
    elif queryset.model is Crawl:
        due = due.exclude(pk__in=owned_crawl_ids())
    # Queue membership comes from retry_at, not status: almost the entire
    # archive can be sealed while only a handful of rows need maintenance.
    # Combining both predicates lets SQLite choose the broad status index and
    # scan/sort archival history on every idle pass (567ms on Cabbage vs 3ms
    # through retry_at). First materialize bounded due IDs using the existing
    # queue index, then apply status/parent filters to those IDs. This also
    # bounds PostgreSQL reads and keeps every cursor closed before a CAS claim.
    due_ids = due.order_by(*ordering).values_list("id", flat=True).paged_iterator(chunk_size=100)
    # Thousands of due siblings may share a pin. Recheck on the next scan and at claim time.
    excluded_pins = set()
    for candidate_ids in batched(due_ids, 100):
        candidates = queryset.filter(id__in=candidate_ids).order_by(*ordering)
        if queryset.model not in (Snapshot, Crawl):
            if (match := candidates.values_list("id", flat=True).first()) is not None:
                return match
            continue
        # A pinned head must not hide later work or change retry_at for eligible peers.
        field = "crawl__config" if queryset.model is Snapshot else "config"
        for pk, query in candidates.values_list("id", KeyTextTransform("CRAWL_AFFINITY", field)):
            if query in excluded_pins:
                continue
            if matches_current_machine(query):
                return pk
            excluded_pins.add(query)
    return None


def _next_snapshot_crawl_id(active_snapshots, *, scoped=False):
    from archivebox.crawls.models import Crawl

    # A remote owner can disappear between recovery passes. Shared queues
    # check the current claim again in _first_due_id before admission.
    admissions = active_snapshots
    if not uses_crawl_claims():
        if not Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED).exists():
            return None
        admissions = admissions.filter(crawl__status=Crawl.StatusChoices.QUEUED)

    # Newest-first chooses which submission goes next, not its URL order:
    # without crawl isolation the admitted snapshot runs alone, so taking it
    # newest-first would capture an imported list's last line first.
    newest_id = _first_due_id(admissions, newest_first=True)
    if newest_id is None:
        return None
    newest = active_snapshots.filter(id=newest_id).values("crawl_id", "retry_at").first()
    if newest is None:
        return None
    # An unparsed submission has only a parent retry_at. Compare it with
    # both queued and interrupted snapshots, or even a single older retry
    # queue can starve every new add. A scoped run has no other contender.
    if not scoped:
        from archivebox.crawls.affinity import matches_current_machine

        unparsed = Crawl.objects.filter(
            status=Crawl.StatusChoices.QUEUED,
            retry_at__gt=newest["retry_at"],
            retry_at__lte=timezone.now(),
            snapshot_set__isnull=True,
        ).exclude(pk__in=owned_crawl_ids())
        if any(matches_current_machine(query) for query in unparsed.values_list(KT("config__CRAWL_AFFINITY"), flat=True)):
            return None
    return newest["crawl_id"]


def _next_queued_crawl_snapshot_id(active_snapshots, *, scoped=False, preferred=None):
    crawl_id = preferred or _next_snapshot_crawl_id(active_snapshots, scoped=scoped)
    if crawl_id is None:
        return None
    # Same within-crawl order as CrawlRunner; see _first_due_id.
    return active_snapshots.filter(crawl_id=crawl_id).order_by("depth", "created_at", "pk").values_list("id", flat=True).first()


def _higher_priority_crawl_waiting(crawl_id: str, active_snapshot_ids: list[str]) -> bool:
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    # Keep one browser and owner for the whole crawl. Other nodes can take
    # new submissions without making this one tear down its active crawl.
    if uses_crawl_claims() or not Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED).exists():
        return False

    # Only new submissions preempt a running crawl (UI responsiveness). A crawl
    # exists to keep one browser open across a long run of URLs, and each
    # switch costs ~30s of setup, a browser relaunch, and a solo warmup capture
    # (measured on cabbage: ~1 snapshot per 3-6 min instead of ~1/min).
    # Neither older backlog nor another crawl's interrupted captures preempt:
    # restarts leave several of those, and yielding to each one re-launched
    # Chrome after every single snapshot. They resume oldest-first when the
    # outer scheduler next picks work (passes in run_pending_crawls).
    # Only the winning crawl matters here, so pass 1 can skip the within-crawl
    # pick _next_queued_crawl_snapshot_id makes. Owned captures finish in this
    # runner; an expired lease must not make one look like a new admission.
    active_snapshots = Snapshot.objects.filter(
        retry_at__lte=timezone.now(),
        crawl__status__in=Crawl.RUNNABLE_STATES,
        status__in=Snapshot.RUNNABLE_STATES,
    ).exclude(id__in=active_snapshot_ids)
    candidate_id = _next_snapshot_crawl_id(active_snapshots)
    if candidate_id is None:
        candidate_id = _first_due_id(
            Crawl.objects.filter(retry_at__lte=timezone.now(), status=Crawl.StatusChoices.QUEUED),
            newest_first=True,
        )
    return candidate_id is not None and str(candidate_id) != crawl_id


def _run_due_crawl_status(
    status: str,
    *,
    crawl_id: str | None,
    lock_seconds: int,
    interactive_interrupts: bool,
    newest_first: bool = False,
    preferred=None,
    wait_for_resources: bool = True,
    foreground_runner_command: Process | None = None,
) -> bool:
    from archivebox.crawls.models import Crawl

    due_crawls = Crawl.objects.filter(
        retry_at__lte=timezone.now(),
        status=status,
    )
    if crawl_id or preferred:
        due_crawls = due_crawls.filter(id=crawl_id or preferred)
    due_crawl_id = _first_due_id(due_crawls, newest_first=newest_first)
    if due_crawl_id is None:
        return False
    due_crawl = Crawl.objects.filter(id=due_crawl_id).first()
    if due_crawl is None:
        return True
    if foreground_runner_command is not None:
        from archivebox.core.takeover_util import command_owns_foreground_runner

        # A foreground add registers before publishing its runnable crawl.
        # Check after selection, or an idle daemon can pick up that new crawl
        # before the newer command's one-shot worker enters the runner gate.
        if not command_owns_foreground_runner(foreground_runner_command, data_dir=CONSTANTS.DATA_DIR):
            return False
    processed = run_due_crawl(
        due_crawl,
        lock_seconds=lock_seconds,
        interactive_interrupts=interactive_interrupts,
        schedule_all_crawls=crawl_id is None,
        wait_for_resources=wait_for_resources,
    )
    # Simultaneous runners may all select the same row. A peer's successful
    # claim changes the next selection, so keep draining instead of exiting.
    return processed or owned_crawl_ids().filter(crawl_id=due_crawl_id).exists()


def _run_due_snapshot_query(
    queryset,
    *,
    lock_seconds: int,
    interactive_interrupts: bool,
    runtime_config,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    due_snapshot_id = _first_due_id(queryset)
    return _run_due_snapshot_id(
        due_snapshot_id,
        lock_seconds=lock_seconds,
        interactive_interrupts=interactive_interrupts,
        runtime_config=runtime_config,
        schedule_all_crawls=schedule_all_crawls,
        wait_for_resources=wait_for_resources,
    )


def _run_due_snapshot_id(
    snapshot_id,
    *,
    lock_seconds: int,
    interactive_interrupts: bool,
    runtime_config,
    schedule_all_crawls: bool = False,
    wait_for_resources: bool = True,
) -> bool:
    from archivebox.core.models import Snapshot

    due_snapshot_id = snapshot_id
    if due_snapshot_id is None:
        return False
    due_snapshot = Snapshot.objects.filter(id=due_snapshot_id).first()
    if due_snapshot is None:
        return True
    processed = run_due_snapshot(
        due_snapshot,
        lock_seconds=lock_seconds,
        interactive_interrupts=interactive_interrupts,
        runtime_config=runtime_config,
        schedule_all_crawls=schedule_all_crawls,
        wait_for_resources=wait_for_resources,
    )
    # Only repeat if the next selection will exclude this entire crawl.
    return processed or owned_crawl_ids().filter(crawl_id=due_snapshot.crawl_id).exists()


def _run_due_binary() -> bool:
    from archivebox.machine.models import Binary, Machine

    due_binary_id = _first_due_id(
        Binary.objects.filter(machine=Machine.current(), retry_at__lte=timezone.now()).exclude(status=Binary.StatusChoices.INSTALLED),
    )
    if due_binary_id is None:
        return False
    due_binary = Binary.objects.filter(id=due_binary_id).first()
    if due_binary is None:
        return True
    return run_due_binary(due_binary, lock_seconds=60)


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
    from archivebox.crawls.base_algorithm import preferred_crawl_id
    from archivebox.crawls.models import Crawl, CrawlSchedule
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process

    crawl_claim_lock_seconds = 10
    # A supervised server starts a dedicated --maintenance-only child.
    # A standalone runner still owns its collection when no supervisor
    # supplies that process. One-shot commands keep their existing scope.
    maintain = maintenance_only or not daemon or os.environ.get("SUPERVISOR_PROCESS_NAME") != "worker_runner"
    runtime_config = get_config()
    operation_config = normalize_runtime_config(runtime_config)
    operation_attributes = current_process_attributes()
    if crawl_id is not None:
        operation_attributes["crawl.id"] = str(crawl_id)
    last_recovery_at = time.monotonic()
    # Poll on startup even when the machine has been up for less than one interval.
    last_retention_at = float("-inf")
    last_retention_repair_at = 0.0
    retention_backfill_cursors: dict = {}
    rule_cursor = None
    seen_rules = set()
    deletion_thread: threading.Thread | None = None
    draining_deletions = threading.Event()
    last_deletion_started: datetime | None = None
    next_deletion_check = 0.0
    idle_seconds = 2.0
    last_optimize_at = 0.0
    orchestrator_started_at = time.monotonic()
    # New peer downloads can be indexed promptly. Historical and storage
    # discovery wait until the daemon has been running for ten minutes.
    scanner = {}
    next_rescan = orchestrator_started_at + 5.0

    def delete_in_background(requested_after: datetime | None) -> None:
        from django.db import connections

        from archivebox.storage.backends import archive_storage
        from archivebox.storage.cleanup import drain_deletions
        from archivebox.workers.archive_jobs import archive_jobs, pending_archive_jobs, run_next_archive_job

        try:
            try:
                with plugin_operation("Snapshot.delete_requested", operation_config, attributes=operation_attributes):
                    archive_jobs()[Snapshot.DELETING_STATE]["run"](batch_size=100, drain=True, requested_after=requested_after)
            finally:
                draining_deletions.clear()
            drain_deletions(archive_storage(), local_only=True)
            run_next_archive_job()
            # After a restart only the durable queue knows about the rest
            # of the batches. Keep draining it on the existing idle cadence.
            if pending_archive_jobs().exists():
                scanner["queued"] = True
        finally:
            connections.close_all()

    while True:
        pass_started = timezone.now()
        # Each pass finishes before its idle sleep, so SQL and dispatched buses
        # have an exported parent without keeping one daemon-long trace open.
        with plugin_operation("run_pending_crawls", operation_config, attributes=operation_attributes):
            raise_if_shutdown_requested()
            # Keep the scheduler alive, but leave work (including recovery,
            # takeover and deletion) queued until this build can commit again.
            if collection_read_only():
                if not daemon:
                    return 1
                time.sleep(idle_seconds)
                continue
            now_monotonic = time.monotonic()
            # A busy queue may never reach the idle pass. Retire expired
            # owners before selecting work, on the existing recovery cadence.
            if daemon and not maintenance_only and now_monotonic - last_recovery_at >= 30.0:
                from archivebox.core.recovery_util import recover_orchestrator_state

                recover_orchestrator_state(crawl_id=crawl_id)
                last_recovery_at = now_monotonic
            if crawl_id is None and not maintenance_only:
                from archivebox.importers.service import tick as tick_importers

                if tick_importers(daemon=daemon):
                    continue
            retention_due = crawl_id is None and now_monotonic - last_retention_at >= (60.0 if daemon else 1.0)
            if maintain and daemon and crawl_id is None and (retention_due or now_monotonic >= next_deletion_check):
                # Check the indexed queue on the normal idle cadence. A busy
                # capture loop must not query it for every dispatched hook.
                next_deletion_check = now_monotonic + idle_seconds
                if deletion_thread is None or not deletion_thread.is_alive():
                    from archivebox.storage.cleanup import pending_persona_deletions
                    from archivebox.workers.archive_jobs import archive_jobs, pending_archive_jobs

                    # New requests need not wait for retention. Only revisit
                    # locked crawls or failed removals on the full sweep.
                    requested_after = None if retention_due else last_deletion_started
                    pending = archive_jobs()[Snapshot.DELETING_STATE]["scan"](requested_after)
                    if (
                        pending.exists()
                        or scanner.pop("queued", False)
                        or (retention_due and (pending_archive_jobs().exists() or pending_persona_deletions(include_storage=True).exists()))
                    ):
                        last_deletion_started = timezone.now()
                        deletion_thread = threading.Thread(
                            target=delete_in_background,
                            args=(requested_after,),
                            name="snapshot-delete",
                            daemon=True,
                        )
                        draining_deletions.set()
                        deletion_thread.start()
            if retention_due:
                if daemon and not maintenance_only:
                    from archivebox.api.snapshot_rules import tick as tick_rules

                    try:
                        rule_cursor = tick_rules(seen_rules, rule_cursor)
                    except Exception:
                        logging.getLogger(__name__).exception("Could not check scheduled snapshot rules")
                last_retention_at = now_monotonic
            if maintain and retention_due:
                if not daemon:
                    Snapshot.delete_requested(batch_size=100)
                for model in (ArchiveResult, Snapshot, Crawl, Process):
                    # Keep the tight scheduler loop anchored on indexed delete_at
                    # columns only. Backfilling missing delete_at values has to read
                    # config JSON for models whose retention policy is scoped to a
                    # Crawl/Snapshot/Process. That repair is still required for
                    # correctness, but it belongs in the idle maintenance block
                    # below, not ahead of every claim attempt.
                    model.delete_expired(batch_size=100, backfill_missing=False)

            if daemon and not maintenance_only and crawl_id is None:
                now = timezone.now()
                for schedule in (
                    CrawlSchedule.objects.filter(is_enabled=True)
                    .annotate(
                        _last_run_created_at=Subquery(
                            Crawl.objects.filter(schedule_id=OuterRef("pk")).order_by("-created_at").values("created_at")[:1],
                        ),
                    )
                    .select_related("template", "template__created_by")
                    .defer("template__urls", "template__config", "template__notes")
                ):
                    if schedule.is_due(now):
                        schedule.dispatch_if_due(now)

            if maintenance_only and not draining_deletions.is_set():
                # Filesystem migration is independent of lifecycle status; do not
                # tick current-layout queued snapshots or start extraction here.
                # Sealed rows can also have index/metadata ticks without a layout
                # migration. Let the same maintenance path settle those ticks;
                # filtering only stale versions leaves them due forever.
                maintenance = (
                    Snapshot.objects.filter(retry_at__lte=timezone.now())
                    .filter(Q(status=Snapshot.StatusChoices.SEALED) | ~Q(fs_version=Snapshot._fs_current_version()))
                    .order_by("retry_at", "created_at")
                )
                maintenance = maintenance.exclude(crawl_id__in=owned_crawl_ids())
                filesystem_snapshot = maintenance.first()
                if filesystem_snapshot:
                    with crawl_lifecycle_lock(str(filesystem_snapshot.crawl_id), blocking=False) as claimed:
                        if claimed and Snapshot.claim_for_worker(filesystem_snapshot, lock_seconds=60):
                            if run_snapshot_maintenance(str(filesystem_snapshot.id)):
                                continue

            has_due_snapshots = False
            has_due_crawls = False
            if not maintenance_only:
                # Check after schedule dispatch and maintenance, which can enqueue
                # work. An idle pass otherwise scans the same empty snapshot queue
                # six times and the crawl queue three times. Successful work below
                # restarts the loop, so these flags never survive a dispatch.
                snapshot_queue = Snapshot.objects.filter(retry_at__lte=timezone.now())
                crawl_queue = Crawl.objects.filter(retry_at__lte=timezone.now())
                if crawl_id:
                    snapshot_queue = snapshot_queue.filter(crawl_id=crawl_id)
                    crawl_queue = crawl_queue.filter(id=crawl_id)
                has_due_snapshots = snapshot_queue.exists()
                has_due_crawls = crawl_queue.exists()
                active_snapshots = _due_snapshots()
                if crawl_id:
                    active_snapshots = active_snapshots.filter(crawl_id=crawl_id)
                shared = daemon and not crawl_id and uses_crawl_claims()
                preferred = preferred_crawl_id(active_snapshots) if shared and (has_due_snapshots or has_due_crawls) else None
                if has_due_snapshots and _run_due_snapshot_id(
                    _next_queued_crawl_snapshot_id(active_snapshots, scoped=crawl_id is not None, preferred=preferred),
                    lock_seconds=60,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    runtime_config=runtime_config,
                    schedule_all_crawls=crawl_id is None,
                ):
                    continue

                # Honor the same choice when the crawl still needs parsing.
                if has_due_crawls and _run_due_crawl_status(
                    Crawl.StatusChoices.QUEUED,
                    crawl_id=crawl_id,
                    lock_seconds=crawl_claim_lock_seconds,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    newest_first=True,
                    preferred=preferred,
                    foreground_runner_command=foreground_runner_command,
                ):
                    continue

                # Started work resumes oldest-first before untouched backlog
                # (policy above _first_due_id).
                if has_due_snapshots and any(
                    _run_due_snapshot_query(
                        due_snapshots,
                        lock_seconds=60,
                        interactive_interrupts=interactive_interrupts,
                        wait_for_resources=not daemon,
                        runtime_config=runtime_config,
                        schedule_all_crawls=crawl_id is None,
                    )
                    for due_snapshots in (active_snapshots.filter(status=Snapshot.StatusChoices.STARTED), active_snapshots)
                ):
                    continue

            if not maintenance_only and has_due_crawls:
                if _run_due_crawl_status(
                    Crawl.StatusChoices.STARTED,
                    crawl_id=crawl_id,
                    lock_seconds=crawl_claim_lock_seconds,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                ):
                    continue

            if not maintenance_only and has_due_snapshots:
                # Canceled-crawl child sealing is important cleanup, but it must
                # not starve live crawl work when a large bulk cancel leaves many
                # children due at once.
                cancelling_snapshots = Snapshot.objects.filter(
                    retry_at__lte=timezone.now(),
                    crawl__status=Crawl.StatusChoices.SEALED,
                    status=Snapshot.StatusChoices.STARTED,
                )
                if crawl_id:
                    cancelling_snapshots = cancelling_snapshots.filter(crawl_id=crawl_id)
                if _run_due_snapshot_query(
                    cancelling_snapshots,
                    lock_seconds=60,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    runtime_config=runtime_config,
                ):
                    continue

            if not maintenance_only and has_due_snapshots:
                pausing_snapshots = Snapshot.objects.filter(
                    retry_at__lte=timezone.now(),
                    crawl__status=Crawl.StatusChoices.PAUSED,
                    status__in=Snapshot.RUNNABLE_STATES,
                )
                if crawl_id:
                    pausing_snapshots = pausing_snapshots.filter(crawl_id=crawl_id)
                if _run_due_snapshot_query(
                    pausing_snapshots,
                    lock_seconds=60,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    runtime_config=runtime_config,
                ):
                    continue

            # Final active-state fallback uses only the retry_at scheduler index and
            # selects an id first. Keep final SEALED rows out of this broad path so
            # large filesystem/index backfills cannot starve newly queued crawls.
            if not maintenance_only and has_due_snapshots:
                due_snapshots = Snapshot.objects.filter(
                    retry_at__lte=timezone.now(),
                    status__in=Snapshot.OPEN_STATES,
                )
                if crawl_id:
                    due_snapshots = due_snapshots.filter(crawl_id=crawl_id)
                if _run_due_snapshot_query(
                    due_snapshots,
                    lock_seconds=60,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    runtime_config=runtime_config,
                ):
                    continue

            # Both threads use the runner's Process claim. Sealed cleanup
            # can take it between sibling deletions, causing the drain to
            # skip rows until the next retention sweep. Only defer this idle
            # cleanup, leaving live captures and archive jobs independent.
            run_sealed_maintenance = not maintenance_only and not draining_deletions.is_set()
            if maintain and run_sealed_maintenance and not skip_sealed_snapshot_maintenance and has_due_snapshots:
                # Final snapshots can still have an explicit filesystem/index-json
                # maintenance tick. Search extraction is invoked directly by the
                # update path and never enters this scheduler through ArchiveResult.
                sealed_snapshots = Snapshot.objects.filter(
                    retry_at__lte=timezone.now(),
                    status=Snapshot.StatusChoices.SEALED,
                )
                if crawl_id:
                    sealed_snapshots = sealed_snapshots.filter(crawl_id=crawl_id)
                if _run_due_snapshot_query(
                    sealed_snapshots,
                    lock_seconds=60,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                    runtime_config=runtime_config,
                ):
                    continue

            if run_sealed_maintenance and has_due_crawls:
                if _run_due_crawl_status(
                    Crawl.StatusChoices.SEALED,
                    crawl_id=crawl_id,
                    lock_seconds=crawl_claim_lock_seconds,
                    interactive_interrupts=interactive_interrupts,
                    wait_for_resources=not daemon,
                ):
                    continue

            if crawl_id is None and not maintenance_only:
                if _run_due_binary():
                    continue

            now_monotonic = time.monotonic()
            if maintain and crawl_id is None and now_monotonic - last_retention_repair_at >= (60.0 if daemon else 0.0):
                for model in (ArchiveResult, Snapshot, Crawl, Process):
                    # No runnable work was found on this scheduler pass. This is
                    # the bounded repair point for missing retention deadlines,
                    # including ArchiveResult rows intentionally saved without
                    # delete_at in the plugin-result hot path. Running it here keeps
                    # DELETE_AFTER resolution fresh without making every hook event
                    # load parent Snapshot/Crawl config.
                    model.delete_expired(batch_size=100, backfill_missing=True, backfill_cursors=retention_backfill_cursors)
                last_retention_repair_at = now_monotonic

            if daemon:
                now_monotonic = time.monotonic()
                # Only idle collection daemons get a turn. Schedule from
                # now so a backlog or a slow mount never earns catch-up pages.
                if maintain and crawl_id is None and now_monotonic >= next_rescan:
                    try:
                        from archivebox.core.rescan import SCAN_INTERVAL, start_continuous_rescan

                        history = now_monotonic - orchestrator_started_at >= 600
                        interval = 5 if scanner.get("jobs", True) else SCAN_INTERVAL
                        next_rescan = now_monotonic + interval
                        if not history:
                            next_rescan = min(next_rescan, orchestrator_started_at + 600)
                        start_continuous_rescan(runtime_config, scanner, history=history)
                    except Exception:
                        next_rescan = now_monotonic + 1800.0
                        logging.getLogger(__name__).exception("Could not start background snapshot rescan")
                # Consider planner statistics at most daily, after an hour of uptime
                # and only while idle. SQLite decides which tables need refreshing;
                # unchanged history must not pay for repeated full index-page counts.
                if maintain and now_monotonic - orchestrator_started_at >= 3600.0 and now_monotonic - last_optimize_at >= 86400.0:
                    run_db_optimize()
                    last_optimize_at = now_monotonic
            elif crawl_id:
                # A foreground add can borrow the server's supervisor, so its
                # process root can be SERVER. Exiting would respawn on every idle pass.
                from archivebox.core.takeover_util import foreground_runner_owner
                from archivebox.crawls.base_algorithm import deferred_crawls

                owner = foreground_runner_owner(data_dir=CONSTANTS.DATA_DIR)
                if owner is None or owner.process_type != Process.TypeChoices.ADD:
                    return 0
                next_due = (
                    Snapshot.objects.filter(crawl_id=crawl_id, status=Snapshot.StatusChoices.QUEUED)
                    .order_by("retry_at")
                    .values_list("retry_at", flat=True)
                    .first()
                )
                if not next_due:
                    return 0
                delay = max(next_due.timestamp(), deferred_crawls.get(compact_uuid(crawl_id), 0)) - time.time()
                if delay <= 0:
                    return 0
                time.sleep(min(idle_seconds, delay))
                continue
            else:
                return 0
        from archivebox.misc.db import wait_for_db_change

        # Only new submissions wake idle runners. Existing work may already
        # be claimed by another worker and must not cause a busy loop.
        # Keep wakeup queries together without charging idle time to the
        # scheduler pass that just finished.
        with plugin_operation("wait_for_db_change", operation_config, attributes=operation_attributes):
            wait_for_db_change(
                "archivebox_crawl_queued",
                lambda: not Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED, created_at__gte=pass_started).exists(),
                timeout=idle_seconds,
            )
