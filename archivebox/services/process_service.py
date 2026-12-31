from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import ClassVar
from uuid import UUID

from asgiref.sync import async_to_sync, sync_to_async
from django.utils import timezone

from abxbus import BaseEvent, UUIDStr
from abx_dl.events import ArchiveResultEvent, ProcessCompletedEvent, ProcessStartedEvent
from django_abxbus import Projection, WriteTrace, drain_write, run_event_now


class ProcessLaunchEvent(BaseEvent):
    """Launch one registered ArchiveBox command in the parent's trace."""


class ProcessRunEvent(BaseEvent):
    """Run the command on a fresh bus linked to its launch event."""

    session_id: UUIDStr


def parse_event_datetime(value: str | None):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if timezone.is_naive(dt):
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


# Keep large inputs and secrets out of timing logs. Only emit the handler's
# public name and process ID, even when detailed tracing is enabled.
hook_writes = WriteTrace[ProcessStartedEvent | ProcessCompletedEvent | ArchiveResultEvent](
    logging.getLogger(__name__),
    enabled=lambda: os.environ.get("ARCHIVEBOX_PERF_TRACE") == "1",
    timestamp=lambda event: parse_event_datetime(event.start_ts if isinstance(event, ProcessStartedEvent) else event.end_ts),
    context=lambda event: f"hook={event.hook_name} pid={getattr(event, 'pid', 0)}",
)


def current_network_interface_with_machine():
    from archivebox.machine.models import NetworkInterface

    current_iface = NetworkInterface.current()
    return NetworkInterface.objects.select_related("machine").get(id=current_iface.id)


def normalize_process_env(env: dict) -> dict:
    from archivebox.config.common import filter_crawl_env, is_sensitive_config_key
    from archivebox.machine.models import PROCESS_STDERR_FILE_KEY, PROCESS_STDOUT_FILE_KEY
    from archivebox.plugins.selection import parse_plugin_selection

    selected_plugins = parse_plugin_selection((env or {}).get("PLUGINS"))
    normalized = {
        key: value
        for key, value in filter_crawl_env(env or {}).items()
        if not is_sensitive_config_key(key) and key not in (PROCESS_STDOUT_FILE_KEY, PROCESS_STDERR_FILE_KEY)
    }
    if selected_plugins is not None:
        from archivebox.config.common import _plugin_enabled_config_keys
        from archivebox.plugins.discovery import get_plugin_catalog

        selected_names = set(get_plugin_catalog().select(selected_plugins))
        for plugin_name, enabled_key in _plugin_enabled_config_keys().items():
            normalized.setdefault(enabled_key, "True" if plugin_name in selected_names else "False")
    return normalized


class ProcessService(Projection):
    LISTENS_TO: ClassVar[list[type[BaseEvent]]] = [
        ProcessStartedEvent,
        ProcessCompletedEvent,
    ]
    EMITS: ClassVar[list[type[BaseEvent]]] = []

    @staticmethod
    @async_to_sync
    async def _dispatch(event: ProcessLaunchEvent | ProcessRunEvent, handler):
        from django.conf import settings
        from archivebox.workers.runner import create_bus

        # The command owns its OS deadline. Cancelling an async waiter cannot
        # stop a synchronous writer or undo a successful Popen.
        bus = create_bus(name="ArchiveBox_process", config=settings.CONFIG, event_timeout=0)
        try:
            bus.on(type(event), handler)
            await run_event_now(bus.emit(event))
        finally:
            await bus.destroy()

    @classmethod
    def launch(cls, process):
        from archivebox.config import CONSTANTS

        async def on_ProcessLaunchEvent(event: ProcessLaunchEvent):
            try:
                await sync_to_async(process.launch)(background=True, cwd=str(CONSTANTS.DATA_DIR))
            except OSError:
                await sync_to_async(process.mark_exited)(exit_code=1)
                raise
            return process.pid

        # One Process row per child. Reuse its UUID so a queued job carries
        # the launch reference without persisting a second ID or a bus object.
        cls._dispatch(ProcessLaunchEvent(event_id=str(process.pk)), on_ProcessLaunchEvent)

    @classmethod
    def run(cls, process, command: Callable[[], None]):
        async def on_ProcessRunEvent(event: ProcessRunEvent):
            # Return to the command's thread for Django and signal handling.
            await sync_to_async(command)()

        # abxbus exports session_id on the root span. An event_parent_id would
        # point outside this process's history and lose the local root.
        code = 1
        try:
            cls._dispatch(ProcessRunEvent(session_id=str(process.pk)), on_ProcessRunEvent)
            code = 0
        finally:
            process.mark_exited(exit_code=code)

    def __init__(self, bus, *, on_started: Callable[[ProcessStartedEvent, str], Awaitable[None]] | None = None):
        self.on_started = on_started
        self._iface = None
        self._crawl_config = None
        self._env_configs = {}
        # A single runner can own several crawls. Keep the actual handles
        # for this bus so telemetry never guesses ownership from a PID alone.
        self.running_hooks: dict[int, asyncio.subprocess.Process] = {}
        super().__init__(bus)
        self.bus.on(ProcessStartedEvent, self.on_ProcessStartedEvent__save_to_db)
        self.bus.on(ProcessCompletedEvent, self.on_ProcessCompletedEvent__save_to_db)

    @staticmethod
    def process_id(event: ProcessStartedEvent | ProcessCompletedEvent | None) -> UUID | None:
        # The handler result belongs to this exact attempt, including retries
        # and failures before spawn. Ignore records returned by other consumers.
        if event is not None:
            for result in event.event_results.values():
                if isinstance(getattr(result.handler.handler, "__self__", None), ProcessService) and isinstance(result.result, dict):
                    # A string never compares equal to the UUID already stored
                    # on a result, causing redundant writes on exit reports.
                    return UUID(result.result["id"])
        return None

    def record_crawl_config(self, machine, persona, crawl):
        from archivebox.machine.models import ConfigSet

        # Freeze the inputs when CrawlRunner reads them. Hook completion can
        # happen much later, after a user has changed Machine or Persona.
        parent = ConfigSet.objects.create(created_from=machine, created_from_label="Machine.config", config=machine.config or {})
        if persona is not None:
            parent = ConfigSet.objects.create(
                parent=parent,
                created_from=persona,
                created_from_label="Persona",
                config=ConfigSet.overrides(persona.get_derived_config(), parent.config),
            )
        self._crawl_config = ConfigSet.objects.create(
            parent=parent,
            created_from=crawl,
            created_from_label="Crawl.config",
            config=ConfigSet.overrides(crawl.config or {}, parent.get_config()),
        )
        self._env_configs.clear()

    def split_env(self, env):
        from abx_dl.config import GlobalConfig
        from archivebox.machine.models import ConfigSet, PROCESS_ENV_KEYS

        if self._crawl_config is None:
            return None, env
        # The executor exports strings and filters plugin settings. Keep the
        # shared values exactly as exported for replay and admin search. PATH
        # and Chrome arguments can repeat across thousands of hook executions.
        # In snapshot isolation, profile and cookie paths include the snapshot
        # ID. A different path per snapshot would duplicate the whole ConfigSet.
        snapshot_id = Path(env["SNAP_DIR"]).name if env.get("SNAP_DIR") else ""
        shared = {
            key: value
            for key, value in env.items()
            if key not in PROCESS_ENV_KEYS
            and not (snapshot_id and isinstance(value, str) and snapshot_id in value)
            and (
                key.endswith("_ENABLED")
                or key in GlobalConfig.model_fields
                or key in {"PATH", "NODE_PATH", "CHROME_ARGS", "CHROME_ARGS_EXTRA", "ACTIVE_PERSONA", "AUTH_STORAGE_FILE"}
                or (key in os.environ and os.environ[key] == value)
            )
        }
        key = json.dumps(shared, sort_keys=True)
        if key not in self._env_configs:
            parent = self._crawl_config
            self._env_configs[key] = ConfigSet.from_config(
                shared,
                parent=parent,
                created_from=parent.created_from,
                created_from_label="env vars",
            ).pk
        return self._env_configs[key], {key: value for key, value in env.items() if key not in shared}

    def current_iface(self):
        if self._iface is None:
            self._iface = current_network_interface_with_machine()
        return self._iface

    async def on_ProcessStartedEvent__save_to_db(self, event: ProcessStartedEvent) -> dict:
        if event.pid and event.subprocess.returncode is None:
            self.running_hooks[event.pid] = event.subprocess
        process = await hook_writes.save(self._save_started_process_to_db, event)
        if self.on_started:
            await self.on_started(event, str(process.id))
        return process.to_json()

    def _save_started_process_to_db(self, event: ProcessStartedEvent):
        from archivebox.machine.models import PROCESS_STDERR_FILE_KEY, PROCESS_STDOUT_FILE_KEY, Process

        iface = self.current_iface()
        owner = Process.current()
        process_type = event.process_type or Process.TypeChoices.HOOK
        worker_type = event.worker_type or ""
        started_at = parse_event_datetime(event.start_ts)
        if started_at is None:
            raise ValueError("ProcessStartedEvent.start_ts is required")
        process_env = normalize_process_env(event.env)
        # Only the host executor can identify these files; never trust child env.
        process_env[PROCESS_STDOUT_FILE_KEY] = str(event.stdout_file)
        process_env[PROCESS_STDERR_FILE_KEY] = str(event.stderr_file)
        process = Process(
            machine=iface.machine,
            iface=iface,
            parent_id=owner.id,
            process_type=process_type,
            worker_type=worker_type,
            pwd=event.output_dir,
            cmd=[event.hook_path, *event.hook_args],
            env=process_env,
            timeout=event.timeout,
            pid=event.pid or None,
            url=event.url or None,
            started_at=started_at,
            status=Process.StatusChoices.RUNNING,
            retry_at=None,
        )
        prior_id, subscribed = process.prepare_hook_start(
            plugin_name=event.plugin_name,
            hook_path=event.hook_path,
        )
        if prior_id is None:
            process.save(force_insert=True, hook_subscribed=subscribed)
        else:
            binary_id = process.binary_id
            process = Process.objects.get(pk=prior_id)
            if process.iface_id != iface.id or process.machine_id != iface.machine_id:
                process.iface = iface
                process.machine = iface.machine
                process.save(update_fields=["iface", "machine", "modified_at"])

            process.pwd = event.output_dir
            process.parent_id = process.parent_id or owner.id
            process.cmd = [event.hook_path, *event.hook_args]
            process.config_set = None
            process.env = process_env
            process.timeout = event.timeout
            process.pid = event.pid or None
            process.url = event.url or process.url
            process.process_type = process_type or process.process_type
            process.worker_type = worker_type or process.worker_type
            process.started_at = started_at
            process.status = process.StatusChoices.RUNNING
            process.retry_at = None
            process.binary_id = binary_id or process.binary_id
            Process.objects.filter(id=process.id).update(
                parent_id=process.parent_id,
                pwd=process.pwd,
                cmd=process.cmd,
                env=process.env,
                timeout=process.timeout,
                pid=process.pid,
                url=process.url,
                process_type=process.process_type,
                worker_type=process.worker_type,
                started_at=process.started_at,
                status=process.status,
                retry_at=process.retry_at,
                binary_id=process.binary_id,
                modified_at=timezone.now(),
            )
        return process

    async def on_ProcessCompletedEvent__save_to_db(self, event: ProcessCompletedEvent) -> dict | None:
        if (hook := self.running_hooks.get(event.pid)) and hook.returncode is not None:
            self.running_hooks.pop(event.pid)
        # Django already serializes thread-sensitive calls. A second queue
        # made every exit wait for every earlier exit to rejoin the ORM
        # executor between queries. Submit once, keeping ordinary autocommit
        # so no database lock spans config processing or another statement.
        # Cleanup must see the real exit even if the waiter timed out.
        return await drain_write(hook_writes.save(self._save_completed_process_to_db, event))

    def _save_completed_process_to_db(self, event: ProcessCompletedEvent) -> dict | None:
        from django.db.models import Exists
        from django.db.models.fields.json import KeyTextTransform

        from archivebox.api.webhook_events import hook_subscriptions
        from archivebox.machine.models import PROCESS_STDERR_FILE_KEY, PROCESS_STDOUT_FILE_KEY, Process

        iface = self.current_iface()
        owner = Process.current()
        process_type = event.process_type or Process.TypeChoices.HOOK
        worker_type = event.worker_type or ""
        started_at = parse_event_datetime(event.start_ts)
        if started_at is None:
            raise ValueError("ProcessCompletedEvent.start_ts is required")
        parent = self.bus.event_history.get(event.event_parent_id or "")
        started_id = self.process_id(parent) if isinstance(parent, ProcessStartedEvent) else None
        if started_id:
            process_query = Process.objects.filter(pk=started_id)
        elif event.pid:
            process_query = Process.objects.filter(machine=iface.machine, pid=event.pid, started_at=started_at)
        else:
            process_query = Process.objects.filter(
                machine=iface.machine,
                process_type=process_type,
                worker_type=worker_type,
                pwd=event.output_dir,
                started_at=started_at,
            )
        # Background hooks exit together. Read only the two live paths from
        # the original environment and check Rules in the same round trip,
        # so their serialized writes don't wait on redundant network reads.
        process = (
            process_query.defer("env", "stdout", "stderr")
            .annotate(
                recorded_stdout=KeyTextTransform(PROCESS_STDOUT_FILE_KEY, "env"),
                recorded_stderr=KeyTextTransform(PROCESS_STDERR_FILE_KEY, "env"),
                hook_subscribed=Exists(hook_subscriptions(Process)),
            )
            .order_by("-modified_at")
            .first()
        )
        process_env = normalize_process_env(event.env)
        if process is None:
            process = Process.objects.create(
                machine=iface.machine,
                iface=iface,
                parent_id=owner.id,
                process_type=process_type,
                worker_type=worker_type,
                pwd=event.output_dir,
                cmd=[event.hook_path, *event.hook_args],
                env=process_env,
                timeout=event.timeout,
                pid=event.pid or None,
                url=event.url or None,
                started_at=started_at,
                status=Process.StatusChoices.RUNNING,
                retry_at=None,
            )

        # Completion archives failed/cancelled logs under their original unique
        # names; successful logs are deleted. Preserve exact live paths otherwise.
        for key, recorded in (
            (PROCESS_STDOUT_FILE_KEY, getattr(process, "recorded_stdout", None)),
            (PROCESS_STDERR_FILE_KEY, getattr(process, "recorded_stderr", None)),
        ):
            if isinstance(recorded, str) and recorded:
                process_env[key] = (
                    str(Path(event.output_dir) / Path(recorded).name) if event.exit_code != 0 or event.cancelled else recorded
                )

        # Keep live hooks self-contained. Commit the FK and overrides with
        # the exit status so interrupted writes never leave a partial env.
        config_set_id = None
        if process_type == Process.TypeChoices.HOOK and self._crawl_config is not None:
            config_set_id, process_env = self.split_env(process_env)
        missing_cmd = not process.cmd
        updates = {
            "machine_id": iface.machine_id,
            "iface_id": iface.id,
            "parent_id": process.parent_id,
            "pwd": event.output_dir,
            "env": process_env,
            "config_set_id": config_set_id,
            "pid": event.pid or process.pid,
            "url": event.url or process.url,
            "process_type": process_type or process.process_type,
            "worker_type": worker_type or process.worker_type,
            "started_at": started_at,
            "ended_at": parse_event_datetime(event.end_ts) or timezone.now(),
            "stdout": event.stdout,
            "stderr": event.stderr,
            "exit_code": event.exit_code,
            "status": Process.StatusChoices.EXITED,
            "retry_at": None,
            "modified_at": timezone.now(),
        }
        if missing_cmd:
            updates["cmd"] = [event.hook_path, *event.hook_args]
        Process.objects.filter(id=process.id).update(hook_subscribed=getattr(process, "hook_subscribed", None), **updates)
        for key, value in updates.items():
            setattr(process, key, value)
        return process.to_json()
