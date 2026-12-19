"""Per-crawl queues for urls-all-at-once."""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import closing, nullcontext
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from asgiref.sync import sync_to_async
from abx_dl import events
from abx_dl.execution import iter_plugin_command
from abx_dl.models import Hook, Plugin
from abx_dl.services.snapshot_service import SnapshotService
from abx_plugins.plugins.base.filesystem import resolve_contained_file

from archivebox.plugins.discovery import get_plugin_apps
from archivebox.plugins.url_outputs import parse_url_output
from archivebox.services.snapshot_preview import primary_html


def useful_html(root, path):
    # Count visible text, not bytes of scripts, styles or challenge pages.
    class Text(HTMLParser):
        tag = title = ""
        length = 0

        def handle_starttag(self, tag, attrs):
            self.tag = tag

        def handle_endtag(self, tag):
            self.tag = ""

        def handle_data(self, data):
            if self.tag == "title":
                self.title += data
            elif self.tag not in {"script", "style"}:
                self.length += len(" ".join(data.split()))

    page = Text()
    with resolve_contained_file(root, path) as (source, _), source.open("rb") as file:
        page.feed(file.read(256 * 1024).decode("utf-8", errors="replace"))
    errors = "captcha|just a moment|client challenge|access denied|403 forbidden|404 not found|checking your browser"
    return page.length >= 500 and not re.search(errors, page.title, re.I)


class PluginQueues:
    def __init__(self, bus, depth: int):
        self.apps = get_plugin_apps()
        limits = {name: app.MAX_CONCURRENT_SNAPSHOTS for name, app in self.apps.items() if hasattr(app, "MAX_CONCURRENT_SNAPSHOTS")}
        limits.update(json.loads(os.environ.get("ARCHIVEBOX_BREADTH_FIRST", "{}")))
        if any(type(n) is not int or n < 1 for n in limits.values()):
            raise ValueError("Expected positive plugin concurrency limits")
        self.limits = limits
        self.shared: set[str] = set()
        self.slots = {name: asyncio.BoundedSemaphore(limit) for name, limit in limits.items()}
        self.waiting: dict[str, dict[BreadthFirstSnapshotService, asyncio.Event]] = {name: {} for name in limits}
        self.by_dir: dict[Path, BreadthFirstSnapshotService] = {}
        self.by_id: dict[str, BreadthFirstSnapshotService] = {}
        self.depth, self.window, self.full = depth, 0, False
        self.refill = asyncio.Event()
        # Recursive pages can download while the parent holds a tab. Still
        # serialize each kind of work per host, without hoarding global slots.
        self.hosts: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

        # One listener per event for the entire crawl. Keep preparation
        # and publication separate to preserve the bus's error boundaries.
        bus.on(events.SnapshotEvent, self.prepare)
        for event in SnapshotService.LISTENS_TO:
            bus.on(event, self.abort if event is events.CrawlAbortEvent else self.route)
        bus.on(events.SnapshotCleanupEvent, self.publish)

    async def route(self, event):
        if isinstance(event, (events.ProcessCompletedEvent, events.ProcessStdoutEvent)):
            owner = self.by_dir.get(Path(event.output_dir).parent)
        else:
            owner = self.by_id.get(event.snapshot_id)
        if owner:
            await getattr(owner, f"on_{type(event).__name__}")(event)

    async def prepare(self, event):
        if owner := self.by_id.get(event.snapshot_id):
            await owner.prepare(event)

    async def publish(self, event):
        if owner := self.by_id.get(event.snapshot_id):
            await owner.publish(event)

    async def abort(self, event):
        for owner in tuple(self.by_id.values()):
            await owner.on_CrawlAbortEvent(event)

    def parked(self) -> int:
        # A snapshot waiting on its first resource has no active process
        # once all independent producers have finished.
        return sum(
            not s.held and all(t.done() for t in s.launches.values()) and s.hooks[0][0].name == name
            for name, waiting in self.waiting.items()
            for s in waiting
        )

    def wake(self, name: str) -> None:
        # Independent results can arrive while a snapshot waits. Recompute
        # priority at dispatch and break ties in insertion order.
        waiting = self.waiting[name]
        if waiting and not self.slots[name].locked():
            # Restore FIFO priority halfway through the attempt budget so
            # a continuing stream of new URLs cannot starve saved pages.
            now = asyncio.get_running_loop().time()

            def priority(service):
                # A JS shell is a better candidate for rendering than a connection failure.
                return 0 if now >= service.promote_at else 3 if service.useful else 1 if service.thin_html else 2

            waiting[min(waiting, key=priority)].set()

    async def acquire(self, name: str, service: BreadthFirstSnapshotService) -> None:
        if self.depth:
            lock = self.hosts.setdefault((service.host, name), asyncio.Lock())
            await lock.acquire()
            service.locks[name] = lock
        waiting = self.waiting[name]
        ready = waiting[service] = asyncio.Event()
        self.wake(name)
        try:
            await ready.wait()
            await self.slots[name].acquire()
        finally:
            # A cancelled waiter must pass its turn to the next snapshot.
            del waiting[service]
            self.wake(name)


class BreadthFirstSnapshotService(SnapshotService):
    """Reuse abx-dl's hook handlers, output barriers and single terminal event."""

    def __init__(self, *args, queues: PluginQueues, prepare, publish, **kwargs):
        super().__init__(*args, **kwargs)
        self.queues = queues
        self.promote_at = asyncio.get_running_loop().time() + self.snapshot_phase_timeout / 2
        self.thin_html = self.cleaning_up = False
        # Replace abx-dl's per-instance subscriptions with the shared
        # handlers above before dispatching any snapshot work.
        super().close()
        self.prepare, self.publish = prepare, publish
        queues.by_dir[self.output_dir] = self
        queues.by_id[self.snapshot.id] = self
        self.useful: set[str] = set()
        self.held: set[str] = set()
        self.background: set[tuple[str, str]] = set()
        self.host = (urlsplit(self.url).hostname or "").rstrip(".")
        self.locks: dict[str, asyncio.Lock] = {}
        self.early_tasks: list[asyncio.Task[None]] = []
        self.launches: dict[str, asyncio.Task[None]] = {}

    def close(self) -> None:
        self.queues.by_dir.pop(self.output_dir, None)
        self.queues.by_id.pop(self.snapshot.id, None)
        super().close()

    async def on_SnapshotEvent(self, event: events.SnapshotEvent) -> None:
        async with nullcontext() if self.queues.depth else self.queues.hosts.setdefault((self.host, ""), asyncio.Lock()):
            try:
                await super().on_SnapshotEvent(event)
            finally:
                # Disabled hooks, pre-spawn failures and interrupted attempts
                # may have no ProcessCompletedEvent to release their slot.
                for name in self.held | self.locks.keys():
                    self.release(name)

    def release(self, name: str) -> None:
        if lock := self.locks.pop(name, None):
            lock.release()
        if name in self.held:
            self.held.remove(name)
            self.queues.slots[name].release()
            self.queues.wake(name)

    async def on_ProcessStdoutEvent(self, event):
        if event.line.startswith("{") and '"Snapshot"' in event.line:
            record = parse_url_output(event.line, event.plugin_name)
            if record and record["type"] == "Snapshot":
                return await self.discover([record])
        await super().on_ProcessStdoutEvent(event)

    async def discover(self, records):
        from archivebox.services.snapshot_service import _load_discovery_context, _project_discovered_snapshots, _read_discovery_outputs

        @sync_to_async
        def project():
            context = _load_discovery_context(self.snapshot.id)
            if not context:
                return []
            created = _project_discovered_snapshots(context, _read_discovery_outputs(context, records))
            self.queues.full = not context[0].crawl.has_remaining_snapshot_capacity()
            return created

        if not self.queues.full and self.snapshot.depth < self.queues.depth and await project():
            self.queues.refill.set()

    async def parse(self, command, path: str) -> None:
        # Commands consume one saved input, stream records and never replace
        # the eventual hook's full manifest. Keep plugin provenance on the host.
        loop = asyncio.get_running_loop()

        def read():
            args = {"url": self.url, "source": self.output_dir / path, "depth": self.snapshot.depth}
            env = {**os.environ, "SNAP_DIR": str(self.output_dir)}
            with closing(iter_plugin_command(command, arguments=args, env=env, cwd=self.output_dir)) as lines:
                for line in lines:
                    if self.queues.full:
                        break
                    record = parse_url_output(line, command.plugin_name)
                    if record and record["type"] == "Snapshot":
                        # Keep at most one pending insert per parser. Closing
                        # the iterator also reaps the process at the crawl limit.
                        asyncio.run_coroutine_threadsafe(self.discover([record]), loop).result()

        await asyncio.to_thread(read)

    async def on_ArchiveResultEvent(self, event: events.ArchiveResultEvent) -> None:
        await super().on_ArchiveResultEvent(event)
        useful = event.status == "succeeded" and any(output.size for output in event.output_files)
        if useful and (path := primary_html(event)):
            if not self.queues.full and self.snapshot.depth < self.queues.depth:
                for name, (plugin, hook) in {p.name: (p, h) for p, h in self.hooks}.items():
                    command = self.catalog.command(name, "parse_urls")
                    if command and await self._should_create_output_dir(plugin, hook):
                        self.early_tasks.append(asyncio.create_task(self.parse(command, path)))
            useful = await asyncio.to_thread(useful_html, self.output_dir, path)
            self.thin_html = not useful
        if event.plugin in self.queues.slots:
            # A failed exit may correct an earlier successful result.
            (self.useful.add if useful else self.useful.discard)(event.plugin)

    async def on_ProcessCompletedEvent(self, event: events.ProcessCompletedEvent) -> None:
        name = event.plugin_name
        if not event.cancelled and name in self.held and Path(event.output_dir) == self.output_dir / name:
            self.background.discard((name, event.hook_name))
            # Multi-hook plugins may keep a shared resource alive across
            # foreground hooks. Release only after their last owner exits.
            if name not in self.queues.shared or (self.cleaning_up and not any(n == name for n, _ in self.background)):
                self.release(name)
                if not self.held:
                    self.queues.refill.set()
        await super().on_ProcessCompletedEvent(event)

    async def on_SnapshotCleanupEvent(self, event: events.SnapshotCleanupEvent) -> None:
        # An abort, failed earlier hook or size limit can skip a launch's
        # original position. Never spawn another writer after cleanup starts.
        self.cleaning_up = True
        for task in self.launches.values():
            task.cancel()
        outcomes = await asyncio.gather(*self.launches.values(), return_exceptions=True)
        await super().on_SnapshotCleanupEvent(event)
        if event.finalize_snapshot:
            for name in tuple(self.held):
                self.release(name)
        await asyncio.gather(*self.early_tasks)
        # If a launch already failed, cancellation above cannot undo it.
        # Report the failure after the other processes have been drained.
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def can_start_early(self, plugin: Plugin, hook: Hook) -> bool:
        allow = getattr(self.queues.apps.get(plugin.name), "can_start_early", None)
        if plugin.name not in self.queues.slots or not allow or not allow(self.url, self.catalog):
            return False
        cfg = plugin.config
        waits = cfg.required_plugins or cfg.wait_for_background_cleanup or cfg.hook_wait_for_output_groups or cfg.input_url_patterns
        return hook.is_background and len(plugin.filter_hooks("Snapshot")) == 1 and not waits

    def on_SnapshotEvent__for_hook(self, plugin, hook, patterns, stop):
        handler = super().on_SnapshotEvent__for_hook

        def start_downloads(event: events.SnapshotEvent, *, producers: bool) -> None:
            for owner, command in self.hooks:
                if command is not hook and bool(owner.config.hook_output_groups) == producers and self.can_start_early(owner, command):
                    self.launches[command.full_name] = asyncio.create_task(launch(event, owner, command))

        async def launch(event: events.SnapshotEvent, owner: Plugin, command: Hook) -> None:
            name = owner.name
            if name in self.queues.slots and name not in self.held:
                # A disabled hook emits no completion to wake the next URL.
                if await self._runnable_hook_config(owner, command) is None:
                    return
                await self.queues.acquire(name, self)
                self.held.add(name)
                if command is self.hooks[0][1] and name in self.queues.shared:
                    start_downloads(event, producers=False)
            if command.is_background:
                self.background.add((name, command.name))
            await handler(owner, command, patterns, stop)(event)

        async def run(event: events.SnapshotEvent) -> None:
            if hook is self.hooks[0][1]:
                # Run output producers even while the first shared resource
                # is occupied. Gate unrelated downloads on its admission.
                start_downloads(event, producers=True)
                if plugin.name not in self.queues.shared:
                    start_downloads(event, producers=False)
            # Rejoin at each original readiness barrier, before any consumer
            # relying on that producer. The hook executes exactly once.
            task = self.launches.pop(hook.full_name, None)
            await (task or launch(event, plugin, hook))

        return run
