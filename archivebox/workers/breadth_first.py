"""Opt-in per-crawl queues for independent Snapshot hooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from abx_dl.events import ProcessCompletedEvent, SnapshotCleanupEvent, SnapshotEvent
from abx_dl.models import Hook, Plugin
from abx_dl.services.snapshot_service import SnapshotService


class PluginQueues:
    def __init__(self, setting: str):
        limits = json.loads(setting)
        if (
            not isinstance(limits, dict)
            or not limits
            or any(name not in {"chrome", "git", "wget", "ytdlp"} or type(limit) is not int or limit < 1 for name, limit in limits.items())
        ):
            raise ValueError('ARCHIVEBOX_BREADTH_FIRST expects positive concurrency limits, e.g. {"chrome":2,"git":2,"wget":6,"ytdlp":3}')
        self.limits = limits
        self.slots = {name: asyncio.BoundedSemaphore(limit) for name, limit in limits.items()}
        # Keep one active capture per host without retaining every host ever visited.
        self.hosts: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class BreadthFirstSnapshotService(SnapshotService):
    """Reuse abx-dl's hook handlers, output barriers and single terminal event."""

    def __init__(self, *args, queues: PluginQueues, **kwargs):
        super().__init__(*args, **kwargs)
        self.queues = queues
        self.held: set[str] = set()
        self.chrome_background: set[str] = set()
        self.cleaning_up = False
        self.launches: dict[str, asyncio.Task[None]] = {}

    async def on_SnapshotEvent(self, event: SnapshotEvent) -> None:
        if event.snapshot_id != self.snapshot.id or event.output_dir != str(self.output_dir):
            return
        host = (urlsplit(event.url).hostname or "").rstrip(".")
        async with self.queues.hosts.setdefault(host, asyncio.Lock()):
            try:
                await super().on_SnapshotEvent(event)
            finally:
                # Disabled hooks, pre-spawn failures and interrupted attempts
                # may have no ProcessCompletedEvent to release their slot.
                for name in tuple(self.held):
                    self.release(name)

    def release(self, name: str) -> None:
        if name in self.held:
            self.held.remove(name)
            self.queues.slots[name].release()

    async def on_ProcessCompletedEvent(self, event: ProcessCompletedEvent) -> None:
        # Background readiness can precede exit by minutes. Release on exit,
        # scoped to this snapshot, even if the browser is still queued.
        # A retry starts a replacement process from the cancelled command
        # directly. Keep its slot reserved until exit or snapshot cleanup.
        if not event.cancelled and event.plugin_name in self.held and Path(event.output_dir) == self.output_dir / event.plugin_name:
            if event.plugin_name == "chrome":
                self.chrome_background.discard(event.hook_name)
                # The tab may close long before cleanup finishes waiting
                # for an unrelated download. Admit the next page immediately.
                if self.cleaning_up and not self.chrome_background:
                    self.release("chrome")
            else:
                self.release(event.plugin_name)
        await super().on_ProcessCompletedEvent(event)

    async def on_SnapshotCleanupEvent(self, event: SnapshotCleanupEvent) -> None:
        if event.snapshot_id != self.snapshot.id or event.output_dir != str(self.output_dir):
            return
        # An abort, failed earlier hook or size limit can skip a launch's
        # original position. Never spawn another writer after cleanup starts.
        self.cleaning_up = True
        for task in self.launches.values():
            task.cancel()
        outcomes = await asyncio.gather(*self.launches.values(), return_exceptions=True)
        self.launches.clear()
        await super().on_SnapshotCleanupEvent(event)
        self.release("chrome")
        # If a launch already failed, cancellation above cannot undo it.
        # Report the failure after the other processes have been drained.
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def can_start_early(self, plugin: Plugin, hook: Hook) -> bool:
        # These hooks also have optional inputs outside required_plugins.
        # Preserve their existing opportunities to reuse captured responses.
        if plugin.name not in {"git", "wget", "ytdlp"} or plugin.name not in self.queues.slots:
            return False
        if plugin.name in {"wget", "ytdlp"} and "staticfile" in self.catalog:
            return False
        if plugin.name == "wget" and "headers" in self.catalog:
            return False
        config = plugin.config
        return (
            hook.is_background
            and len(plugin.filter_hooks("Snapshot")) == 1
            and not config.required_plugins
            and not config.wait_for_background_cleanup
            and not config.hook_wait_for_output_groups
            and not config.input_url_patterns
        )

    def on_SnapshotEvent__for_hook(self, plugin, hook, patterns, stop):
        handler = super().on_SnapshotEvent__for_hook

        async def launch(event: SnapshotEvent, owner: Plugin, command: Hook) -> None:
            name = owner.name
            if name in self.queues.slots and name not in self.held:
                # A disabled hook emits no completion to wake the next URL.
                if await self._runnable_hook_config(owner, command) is None:
                    return
                await self.queues.slots[name].acquire()
                self.held.add(name)
            if name == "chrome" and command.is_background:
                self.chrome_background.add(command.name)
            await handler(owner, command, patterns, stop)(event)

        async def run(event: SnapshotEvent) -> None:
            if hook is self.hooks[0][1]:
                # Start independent producers under the same SnapshotEvent.
                # A full yt-dlp queue must not hold up wget or Chrome.
                for owner, command in self.hooks:
                    if self.can_start_early(owner, command):
                        self.launches[command.full_name] = asyncio.create_task(launch(event, owner, command))
            # Rejoin at each original readiness barrier, before any consumer
            # relying on that producer. The hook executes exactly once.
            task = self.launches.pop(hook.full_name, None)
            if task is not None:
                await task
            else:
                await launch(event, plugin, hook)

        return run
