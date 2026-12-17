from __future__ import annotations

import asyncio
import contextvars
import json
import os
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from asgiref.sync import sync_to_async
from django.utils import timezone

from abxbus import BaseEvent
from abx_dl.events import CrawlCleanupEvent, CrawlCompletedEvent, ProcessCompletedEvent, ProcessStartedEvent, SnapshotEvent
from abx_dl.services.base import BaseService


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


class ProcessService(BaseService):
    LISTENS_TO: ClassVar[list[type[BaseEvent]]] = [
        ProcessStartedEvent,
        ProcessCompletedEvent,
        CrawlCleanupEvent,
        CrawlCompletedEvent,
    ]
    EMITS: ClassVar[list[type[BaseEvent]]] = []

    def __init__(self, bus):
        self._iface = None
        self._crawl_config = None
        self._env_configs = {}
        self._completed_queue: asyncio.Queue[tuple[ProcessCompletedEvent, contextvars.Context, asyncio.Future[dict | None]]] = (
            asyncio.Queue()
        )
        self._completed_worker: asyncio.Task | None = None
        super().__init__(bus)
        self.bus.on(ProcessStartedEvent, self.on_ProcessStartedEvent__save_to_db)
        self.bus.on(ProcessCompletedEvent, self.on_ProcessCompletedEvent__save_to_db)
        self.bus.on(CrawlCleanupEvent, self.on_CrawlCleanupEvent__flush_completed)
        self.bus.on(CrawlCompletedEvent, self.on_CrawlCompletedEvent__flush_completed)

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

    async def current_iface(self):
        if self._iface is None:
            self._iface = await sync_to_async(current_network_interface_with_machine, thread_sensitive=True)()
        return self._iface

    async def on_ProcessStartedEvent__save_to_db(self, event: ProcessStartedEvent) -> dict:
        from archivebox.machine.models import PROCESS_STDERR_FILE_KEY, PROCESS_STDOUT_FILE_KEY, Process

        iface = await self.current_iface()
        owner = await sync_to_async(Process.current, thread_sensitive=True)()
        process_type = event.process_type or Process.TypeChoices.HOOK
        worker_type = event.worker_type or ""
        started_at = parse_event_datetime(event.start_ts)
        if started_at is None:
            raise ValueError("ProcessStartedEvent.start_ts is required")
        if event.pid:
            process_query = Process.objects.filter(machine=iface.machine, pid=event.pid, started_at=started_at)
        else:
            process_query = Process.objects.filter(
                machine=iface.machine,
                process_type=process_type,
                worker_type=worker_type,
                pwd=event.output_dir,
                started_at=started_at,
            )
        process = await process_query.order_by("-modified_at").afirst()
        process_env = normalize_process_env(event.env)
        # Only the host executor can identify these files; never trust child env.
        process_env[PROCESS_STDOUT_FILE_KEY] = str(event.stdout_file)
        process_env[PROCESS_STDERR_FILE_KEY] = str(event.stderr_file)
        if process is None:
            # Every hook start lands here. Insert the row complete, binary
            # included, rather than inserting it and then rewriting every
            # column again: the runner's single DB thread is shared by all
            # concurrent hooks' starts, results and completions.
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
            await sync_to_async(process.hydrate_binary_from_context, thread_sensitive=True)(
                plugin_name=event.plugin_name,
                hook_path=event.hook_path,
            )
            await process.asave(force_insert=True)
        else:
            if process.iface_id != iface.id or process.machine_id != iface.machine_id:
                process.iface = iface
                process.machine = iface.machine
                await process.asave(update_fields=["iface", "machine", "modified_at"])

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
            await sync_to_async(process.hydrate_binary_from_context, thread_sensitive=True)(
                plugin_name=event.plugin_name,
                hook_path=event.hook_path,
            )
            await Process.objects.filter(id=process.id).aupdate(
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
        if event.hook_name.startswith("on_Snapshot"):
            snapshot_event = await self.bus.find(
                SnapshotEvent,
                past=True,
                future=False,
                where=lambda candidate: self.bus.event_is_child_of(event, candidate),
            )
            if snapshot_event is not None:
                from .archive_result_service import mark_archiveresult_started

                await sync_to_async(mark_archiveresult_started, thread_sensitive=True)(
                    event,
                    snapshot_id=snapshot_event.snapshot_id,
                    process_id=str(process.id),
                )
        return process.to_json()

    async def _completed_worker_loop(self) -> None:
        while True:
            event, context, result = await self._completed_queue.get()
            try:
                # The queue serializes writes, but each item belongs to its own
                # event handler. A long-lived consumer otherwise inherits the
                # first completion's trace and attributes every later query to it.
                value = await asyncio.create_task(self._save_completed_process_to_db(event), context=context)
                if not result.done():
                    result.set_result(value)
            except Exception as error:
                if not result.done():
                    result.set_exception(error)
            finally:
                self._completed_queue.task_done()

    def _ensure_completed_worker(self) -> None:
        if self._completed_worker is None or self._completed_worker.done():
            self._completed_worker = asyncio.create_task(self._completed_worker_loop(), context=contextvars.Context())

    async def on_ProcessCompletedEvent__save_to_db(self, event: ProcessCompletedEvent) -> dict | None:
        self._ensure_completed_worker()
        result = asyncio.get_running_loop().create_future()
        await self._completed_queue.put((event, contextvars.copy_context(), result))
        return await result

    async def flush_completed(self) -> None:
        await self._completed_queue.join()

    async def on_CrawlCleanupEvent__flush_completed(self, event: CrawlCleanupEvent) -> None:
        await self.flush_completed()

    async def on_CrawlCompletedEvent__flush_completed(self, event: CrawlCompletedEvent) -> None:
        await self.flush_completed()

    async def _save_completed_process_to_db(self, event: ProcessCompletedEvent) -> dict | None:
        from archivebox.machine.models import PROCESS_STDERR_FILE_KEY, PROCESS_STDOUT_FILE_KEY, Process

        iface = await self.current_iface()
        owner = await sync_to_async(Process.current, thread_sensitive=True)()
        process_type = event.process_type or Process.TypeChoices.HOOK
        worker_type = event.worker_type or ""
        started_at = parse_event_datetime(event.start_ts)
        if started_at is None:
            raise ValueError("ProcessCompletedEvent.start_ts is required")
        if event.pid:
            process_query = Process.objects.filter(machine=iface.machine, pid=event.pid, started_at=started_at)
        else:
            process_query = Process.objects.filter(
                machine=iface.machine,
                process_type=process_type,
                worker_type=worker_type,
                pwd=event.output_dir,
                started_at=started_at,
            )
        process = await process_query.order_by("-modified_at").afirst()
        process_env = normalize_process_env(event.env)
        if process is None:
            await Process.objects.acreate(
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
            process = await process_query.order_by("-modified_at").afirst()
            if process is None:
                return

        # Completion archives failed/cancelled logs under their original unique
        # names; successful logs are deleted. Preserve exact live paths otherwise.
        for key in (PROCESS_STDOUT_FILE_KEY, PROCESS_STDERR_FILE_KEY):
            recorded = process.get_process_env_value(key)
            if isinstance(recorded, str) and recorded:
                process_env[key] = (
                    str(Path(event.output_dir) / Path(recorded).name) if event.exit_code != 0 or event.cancelled else recorded
                )

        # Keep live hooks self-contained. Commit the FK and overrides with
        # the exit status so interrupted writes never leave a partial env.
        config_set_id = None
        if process_type == Process.TypeChoices.HOOK and self._crawl_config is not None:
            config_set_id, process_env = await sync_to_async(self.split_env, thread_sensitive=True)(process_env)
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
        await Process.objects.filter(id=process.id).aupdate(**updates)
        for key, value in updates.items():
            setattr(process, key, value)
        return process.to_json()
