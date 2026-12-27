"""Per-crawl queues for urls-all-at-once."""

from __future__ import annotations

from threading import Event
from typing import cast
import asyncio
import os
from contextlib import closing
from functools import partial
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from asgiref.sync import sync_to_async
from abx_dl import events
from abx_dl.execution import iter_plugin_command
from abx_dl.models import Hook, Plugin
from abx_dl.services import crawl_service, snapshot_service

from archivebox.crawls.base_algorithm import BaseAlgorithm
from archivebox.plugins.discovery import get_plugin_app, get_plugin_catalog
from archivebox.plugins.url_outputs import parse_url_output
from archivebox.services.snapshot_preview import primary_html


class AlgorithmURLsAllAtOnce(BaseAlgorithm):
    def __init__(self, plugins, depth: int, window: int, config, start_profile=None):
        # A snapshot can override PLUGINS. Reserve capacity by installed
        # plugin, but size the initial burst only for this crawl's selection.
        catalog = get_plugin_catalog()
        # Resolve limits on the worker that claimed the crawl. Only a plugin
        # can say whether its own capacity follows the configured window.
        limits = {name: plugin.config.concurrency for name, plugin in catalog.items() if plugin.config.concurrency is not None}
        self.dynamic_limits = {}
        self.configured = int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"])
        for name, default in limits.items():
            if resolve := getattr(get_plugin_app(name), "get_max_concurrent_snapshots", None):
                self.dynamic_limits[name] = resolve, default
                limits[name] = resolve(config) or default
        # The same dependency graph determines which resources must remain
        # available to other plugins during background cleanup.
        self.shared = limits.keys() & {name for plugin in catalog.values() for name in plugin.config.required_plugins}
        selected = plugins.keys() & limits.keys()
        self.initial = max(1, sum(max((limits[n] for n in names), default=0) for names in (selected - self.shared, selected & self.shared)))
        self.slots = limits
        self.in_use = dict.fromkeys(limits, 0)
        self.waiting: dict[str, dict[SnapshotService, asyncio.Event]] = {name: {} for name in limits}
        self.depth, self.full = depth, False
        self.start_profile = start_profile if config["CHROME_ISOLATION"] == "crawl" else None
        self.snapshot_service = partial(SnapshotService, queues=self)
        self.parallel = bool(selected & self.shared and selected - self.shared)
        self.finishing: set[str] = set()
        self.refill = asyncio.Event()
        self.start_setup = asyncio.Event()
        self.setup: asyncio.Task | None = None
        # Recursive pages can download while the parent holds a tab. Still
        # serialize each kind of work per host, without hoarding global slots.
        self.hosts: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    def stream_urls(self):
        return self.depth > 0 and not self.full

    def active(self, tracked):
        # Saved-file hooks still contribute to the runner's measured memory.
        # Only capacity() can discount them once their browser slot is free.
        return tracked - self.parked()

    def update_limits(self, config):
        configured = int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"])
        if self.configured == configured:
            return
        # A saved concurrency edit must reach the producers too. Keep each
        # queue and its active owners intact, including while shrinking.
        self.configured = configured
        for name, (resolve, default) in self.dynamic_limits.items():
            self.slots[name] = resolve(config) or default
            self.wake(name)

    def capacity(self, tracked, window):
        # Allow at most one extra window of saved-file work. Parked URLs
        # cost no producer slot but still count against the capture window.
        capturing = tracked - min(window, len(self.finishing))
        return capturing - self.parked(), window - capturing

    def pending_snapshots(self, pending, busy, slots):
        # Per-host locks serialize browser work. A run of links from one
        # page can otherwise occupy every slot while other hosts wait. Look
        # only a short way ahead and keep FIFO within each host and depth.
        active = list(busy.values_list("pk", "reversed_domain"))
        busy = {host for _, host in active}
        # At depth zero the host lock outlives the browser slot. Spending
        # that slot on the same host only parks another event tree until
        # hashing finishes. Recursive crawls lock each producer separately.
        finishing = {host for pk, host in active if str(pk) in self.finishing} if not self.depth else set()
        # Exclude before slicing so a short page really is the end of the queue.
        if finishing:
            pending = pending.exclude(reversed_domain__in=finishing)
        candidates = []
        for pk, depth, host in pending.values_list("pk", "depth", "reversed_domain")[: max(64, slots)]:
            candidates.append((depth, host in busy, pk, host))
            busy.add(host)
        candidates.sort(key=lambda item: item[:2])
        return [(pk, host) for _, _, pk, host in candidates[:slots]]

    async def first_batch(self, snapshot_ids, slots, pending):
        if 1 < slots < len(snapshot_ids):
            return await pending([], slots)
        return snapshot_ids[:slots]

    async def crawl_service(self, install_plugins, setup_hooks, install, finish_setup):
        # Resolve the independent producers first. Leave every other
        # binary ahead of CrawlSetup, in the same order as before.
        inputs = {name for plugin in install_plugins for name in plugin.input_plugins}
        early = [p for p in install_plugins if p.name in self.slots and p.name in inputs and not p.filter_hooks("CrawlSetup")]
        if early and setup_hooks:
            await install(early)
            remaining = [p for p in install_plugins if p not in early]
            return partial(CrawlService, queues=self, install=partial(finish_setup, remaining))
        await finish_setup(install_plugins)
        return crawl_service.CrawlService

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
        if waiting and self.in_use[name] < self.slots[name]:
            # Restore FIFO priority halfway through the attempt budget so
            # a continuing stream of new URLs cannot starve saved pages.
            now = asyncio.get_running_loop().time()

            def priority(service):
                return 0 if now >= service.promote_at else 2 if service.useful else 1

            waiting[min(waiting, key=priority)].set()

    async def acquire(self, name: str, service: SnapshotService) -> None:
        if self.depth or not name:
            lock = self.hosts.setdefault((service.host, name), asyncio.Lock())
            # A host waiter has no tab. Keep its place in this FIFO while
            # letting the daemon put spare capacity toward another crawl.
            blocked = lock.locked() and (not name or name in self.shared) and not service.held
            self.waiting_for_host += int(blocked)
            try:
                await lock.acquire()
            finally:
                self.waiting_for_host -= int(blocked)
            service.locks[name] = lock
            if not name:
                return
        waiting = self.waiting[name]
        ready = waiting[service] = asyncio.Event()
        self.wake(name)
        try:
            # A resize or cancellation can change who has a turn after
            # wake(). Check and take the slot in the same event-loop turn.
            while True:
                await ready.wait()
                if self.in_use[name] < self.slots[name]:
                    break
                ready.clear()
            self.in_use[name] += 1
            service.held.add(name)
        finally:
            # A cancelled waiter must pass its turn to the next snapshot.
            del waiting[service]
            self.wake(name)


class CrawlService(crawl_service.CrawlService):
    """Overlap shared setup with independent snapshot downloads."""

    def __init__(self, *args, queues, install, **kwargs):
        super().__init__(*args, **kwargs)
        self.queues, self.install = queues, install

    async def on_CrawlSetupEvent(self, event):
        async def on_started(event: events.ProcessStartedEvent):
            self.queues.start_setup.set()

        async def setup():
            # Building every binary's environment occupies this event loop.
            # Give the first producer a chance to spawn, without waiting for
            # its stdout, network response or successful completion.
            listener = self.bus.on(events.ProcessStartedEvent, on_started)
            try:
                await self.queues.start_setup.wait()
            finally:
                self.bus.off(events.ProcessStartedEvent, listener)
            await self.install()
            async with asyncio.timeout(event.event_timeout):
                await super(CrawlService, self).on_CrawlSetupEvent(event)

        self.queues.setup = asyncio.create_task(setup())

    async def on_CrawlCleanupEvent(self, event):
        # Cancellation may leave no snapshot waiting for shared setup.
        # Finish its launches before the normal service tears them down.
        try:
            if self.queues.setup:
                self.queues.start_setup.set()
                await self.queues.setup
        finally:
            await super().on_CrawlCleanupEvent(event)


class SnapshotService(snapshot_service.SnapshotService):
    """Reuse abx-dl's hook handlers, output barriers and single terminal event."""

    def __init__(self, *args, queues: AlgorithmURLsAllAtOnce, **kwargs):
        super().__init__(*args, **kwargs)
        self.queues = queues
        assert queues.refill is not None
        self.refill = queues.refill
        self.promote_at = asyncio.get_running_loop().time() + self.snapshot_phase_timeout / 2
        self.useful: set[str] = set()
        self.held: set[str] = set()
        self.inputs = {name for plugin in self.catalog.values() for name in plugin.input_plugins}
        self.unfinished: dict[str, set[str]] = {}
        for plugin, hook in self.hooks:
            if plugin.name in queues.slots:
                self.unfinished.setdefault(plugin.name, set()).add(hook.name)
        self.host = (urlsplit(self.url).hostname or "").rstrip(".")
        self.locks: dict[str, asyncio.Lock] = {}
        self.early_tasks: list[asyncio.Task[None]] = []
        self.launches: dict[str, asyncio.Task[None]] = {}

    async def wait_for_turn(self, event: events.SnapshotEvent, pending) -> bool:
        # A parked URL has no process to kill. Wake its wait directly so X
        # frees the lease without waiting for another URL on the same host.
        # acquire records ownership before returning, even if both finish
        # together. The normal cleanup below releases exactly those slots.
        stopped = asyncio.create_task(event._force_stop_signal.wait())
        turn = asyncio.ensure_future(pending)
        try:
            await asyncio.wait((turn, stopped), return_when=asyncio.FIRST_COMPLETED)
            if turn.done():
                turn.result()
            return not event._force_stop_signal.is_set()
        finally:
            stopped.cancel()
            turn.cancel()
            await asyncio.gather(stopped, turn, return_exceptions=True)

    async def on_SnapshotEvent(self, event: events.SnapshotEvent) -> None:
        if event.output_dir != str(self.output_dir) or event.snapshot_id != self.snapshot.id:
            return
        try:
            if not self.queues.depth:
                await self.wait_for_turn(event, self.queues.acquire("", self))
            # Even stopped URLs need abx-dl's cleanup and completion events.
            await super().on_SnapshotEvent(event)
        finally:
            # Disabled hooks, pre-spawn failures and interrupted attempts
            # may have no ProcessCompletedEvent to release their slot.
            for name in self.held | self.locks.keys():
                self.release(name)
            self.queues.finishing.discard(self.snapshot.id)
            # Cancelling to_thread only cancels the waiter. Signal the
            # command iterator and join it before detaching this attempt.
            if self.early_tasks:
                self._abort_signal.set()
                await asyncio.gather(*self.early_tasks, return_exceptions=True)

    def release(self, name: str) -> None:
        if lock := self.locks.pop(name, None):
            lock.release()
        if name in self.held:
            self.held.remove(name)
            self.queues.in_use[name] -= 1
            self.queues.wake(name)
            if name in self.queues.shared and not self.held & self.queues.shared:
                self.queues.finishing.add(self.snapshot.id)
                self.refill.set()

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
            if not context or self._abort_signal.is_set():
                return []
            created = _project_discovered_snapshots(context, _read_discovery_outputs(context, records=records))
            self.queues.full = not context[0].crawl.has_remaining_snapshot_capacity()
            return created

        if not self.queues.full and not self._abort_signal.is_set() and self.snapshot.depth < self.queues.depth and await project():
            self.refill.set()

    async def parse(self, command, path: str) -> None:
        # Commands consume one saved input, stream records and never replace
        # the eventual hook's full manifest. Keep plugin provenance on the host.
        loop = asyncio.get_running_loop()

        def read():
            args = {"url": self.url, "source": self.output_dir / path, "depth": self.snapshot.depth}
            env = {**os.environ, "SNAP_DIR": str(self.output_dir)}
            with closing(
                iter_plugin_command(command, arguments=args, env=env, cwd=self.output_dir, stop_event=cast(Event, self._abort_signal)),
            ) as lines:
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
        path = primary_html(event)
        if useful and path:
            if not self.queues.full and self.snapshot.depth < self.queues.depth:
                for name, (plugin, hook) in {p.name: (p, h) for p, h in self.hooks}.items():
                    command = self.catalog.command(name, "parse_urls")
                    if command and await self._should_create_output_dir(plugin, hook):
                        self.early_tasks.append(asyncio.create_task(self.parse(command, path)))
        if event.plugin in self.queues.slots or path or event.plugin in self.useful:
            # A failed exit may correct an earlier successful result.
            (self.useful.add if useful else self.useful.discard)(event.plugin)

    async def on_ProcessCompletedEvent(self, event: events.ProcessCompletedEvent) -> None:
        name = event.plugin_name
        if name in self.held and event.output_dir == str(self.output_dir / name):
            # An interrupted hook may retry. The last completed hook in this
            # snapshot releases the plugin while unrelated work continues.
            remaining = self.unfinished[name]
            if not event.cancelled:
                remaining.discard(event.hook_name)
            if not remaining:
                self.release(name)
                if not self.held:
                    self.refill.set()
            elif event.is_background and await self.bus.find(
                events.SnapshotCleanupEvent,
                snapshot_id=self.snapshot.id,
                event_completed_at=None,
            ):
                # Cleanup can stop background processes before all scheduled
                # hooks ran. Confirm this plugin's writers have actually exited.
                running = await self.bus.find(
                    events.ProcessStartedEvent,
                    plugin_name=name,
                    output_dir=event.output_dir,
                    where=lambda started: started.subprocess.returncode is None,
                )
                if not running:
                    self.release(name)
        await super().on_ProcessCompletedEvent(event)

    async def on_SnapshotCleanupEvent(self, event: events.SnapshotCleanupEvent) -> None:
        if event.output_dir != str(self.output_dir) or event.snapshot_id != self.snapshot.id:
            return
        # Only final cleanup can discard launches whose original position
        # was skipped. Earlier barriers still need their results.
        if event.finalize_snapshot:
            for task in self.launches.values():
                task.cancel()
        outcomes = await asyncio.gather(*self.launches.values(), return_exceptions=True)
        # abx-dl already waits for every writer and result consumer at
        # this barrier. No second process registry or shutdown order is needed.
        await super().on_SnapshotCleanupEvent(event)
        # Release producer slots for other hosts. The per-snapshot lock
        # stays with on_SnapshotEvent until saved-file hooks finish too.
        for name in tuple(self.held):
            self.release(name)
        # Keep the actual worker awaitable if cleanup itself is cancelled.
        await asyncio.gather(*(asyncio.shield(task) for task in self.early_tasks))
        self.early_tasks.clear()
        # If a launch already failed, cancellation above cannot undo it.
        # Report the failure after the other processes have been drained.
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def can_start_early(self, plugin: Plugin, hook: Hook) -> bool:
        allow = getattr(get_plugin_app(plugin.name), "can_start_early", None)
        if plugin.name not in self.queues.slots or not allow or not allow(self.url, self.catalog):
            return False
        cfg = plugin.config
        waits = cfg.required_plugins or cfg.hooks or plugin.urls_for(hook)
        return hook.is_background and len(plugin.filter_hooks("Snapshot")) == 1 and not waits and not plugin.filter_hooks("CrawlSetup")

    def on_SnapshotEvent__for_hook(self, plugin, hook, patterns, stop):
        handler = super().on_SnapshotEvent__for_hook

        def start_downloads(event: events.SnapshotEvent, *, producers: bool) -> None:
            for owner, command in self.hooks:
                if command is not hook and (owner.name in self.inputs) == producers and self.can_start_early(owner, command):
                    self.launches[command.full_name] = asyncio.create_task(launch(event, owner, command))

        async def launch(event: events.SnapshotEvent, owner: Plugin, command: Hook) -> None:
            name = owner.name
            if name in self.queues.slots and name not in self.held:
                # A disabled hook emits no completion to wake the next URL.
                if await self._runnable_hook_config(owner, command) is None:
                    return
                if not await self.wait_for_turn(event, self.queues.acquire(name, self)):
                    return
                if command is self.hooks[0][1] and name in self.queues.shared:
                    start_downloads(event, producers=False)
            await handler(owner, command, patterns, stop)(event)

        async def run(event: events.SnapshotEvent) -> None:
            if hook is self.hooks[0][1]:
                # Run output producers even while the first shared resource
                # is occupied. Gate unrelated downloads on its admission.
                start_downloads(event, producers=True)
                if self.queues.setup:
                    # A disabled, skipped or failed launch may never spawn.
                    if not self.launches:
                        self.queues.start_setup.set()
                    elif not self.queues.start_setup.is_set():
                        for task in self.launches.values():
                            task.add_done_callback(lambda _: self.queues.start_setup.set())
                    if not await self.wait_for_turn(event, asyncio.shield(self.queues.setup)) or await self.should_abort():
                        return
                if plugin.name not in self.queues.shared:
                    start_downloads(event, producers=False)
            # Rejoin at each original readiness barrier, before any consumer
            # relying on that producer. The hook executes exactly once.
            task = self.launches.pop(hook.full_name, None)
            await (task or launch(event, plugin, hook))

        return run
