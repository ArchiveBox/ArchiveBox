"""Per-crawl queues for urls-all-at-once."""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import sys
from contextlib import nullcontext
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from asgiref.sync import sync_to_async
from abx_dl import events
from abx_dl.models import Hook, Plugin
from abx_dl.services.snapshot_service import SnapshotService

from archivebox.plugins.url_outputs import parse_url_output


class PageText(HTMLParser):
    """Avoid demoting a page on the strength of a JS shell or a challenge."""

    def __init__(self):
        super().__init__()
        self.tag = ""
        self.title = ""
        self.length = 0

    def handle_starttag(self, tag, attrs):
        self.tag = tag

    def handle_endtag(self, tag):
        self.tag = ""

    def handle_data(self, data):
        if self.tag == "title":
            self.title += data
        elif self.tag not in {"script", "style"}:
            self.length += len(" ".join(data.split()))


def useful_html(path: Path) -> bool:
    # This sample only affects queue priority. All hooks still run.
    with path.open("rb") as file:
        page = PageText()
        page.feed(file.read(256 * 1024).decode("utf-8", errors="replace"))
    return page.length >= 500 and not re.search(
        "captcha|just a moment|client challenge|access denied|403 forbidden|404 not found|checking your browser",
        page.title,
        re.I,
    )


class PluginQueues:
    def __init__(self, depth: int):
        limits = json.loads(os.environ.get("ARCHIVEBOX_BREADTH_FIRST", '{"chrome":2,"wget":12,"git":2,"ytdlp":3}'))
        if (
            not isinstance(limits, dict)
            or not limits
            or any(name not in {"chrome", "git", "wget", "ytdlp"} or type(limit) is not int or limit < 1 for name, limit in limits.items())
        ):
            raise ValueError('ARCHIVEBOX_BREADTH_FIRST expects positive concurrency limits, e.g. {"chrome":2,"git":2,"wget":6,"ytdlp":3}')
        self.limits = limits
        self.slots = {name: asyncio.BoundedSemaphore(limit) for name, limit in limits.items()}
        self.waiting: dict[str, dict[BreadthFirstSnapshotService, asyncio.Event]] = {name: {} for name in limits}
        self.by_dir: dict[Path, BreadthFirstSnapshotService] = {}
        self.by_id: dict[str, BreadthFirstSnapshotService] = {}
        self.depth = depth
        self.window = 0
        self.full = False
        self.refill = asyncio.Event()
        # Recursive pages can download while the parent holds a tab. Still
        # serialize each kind of work per host, without hoarding global slots.
        self.hosts: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    def bind(self, bus) -> None:
        # Register once per crawl so waiting pages don't add eight listeners
        # to every other page. Preserve serial preparation and publication.
        bus.on(events.SnapshotEvent, self.prepare)
        bus.on(events.SnapshotEvent, self.run)
        bus.on(events.SnapshotCleanupEvent, self.cleanup)
        bus.on(events.SnapshotCleanupEvent, self.publish)
        bus.on(events.CrawlAbortEvent, self.abort)
        bus.on(events.ProcessCompletedEvent, self.completed)
        bus.on(events.ProcessStdoutEvent, self.stdout)
        bus.on(events.ArchiveResultEvent, self.result)

    async def prepare(self, event: events.SnapshotEvent) -> None:
        if owner := self.by_id.get(event.snapshot_id):
            await owner.prepare(event)

    async def run(self, event: events.SnapshotEvent) -> None:
        if owner := self.by_id.get(event.snapshot_id):
            await owner.on_SnapshotEvent(event)

    async def cleanup(self, event: events.SnapshotCleanupEvent) -> None:
        if owner := self.by_id.get(event.snapshot_id):
            await owner.on_SnapshotCleanupEvent(event)

    async def publish(self, event: events.SnapshotCleanupEvent) -> None:
        if owner := self.by_id.get(event.snapshot_id):
            await owner.publish(event)

    async def abort(self, event: events.CrawlAbortEvent) -> None:
        for owner in tuple(self.by_id.values()):
            await owner.on_CrawlAbortEvent(event)

    async def completed(self, event: events.ProcessCompletedEvent) -> None:
        if owner := self.by_dir.get(Path(event.output_dir).parent):
            await owner.on_ProcessCompletedEvent(event)

    async def stdout(self, event: events.ProcessStdoutEvent) -> None:
        if owner := self.by_dir.get(Path(event.output_dir).parent):
            if event.plugin_name.startswith("parse_") and event.line.startswith("{"):
                record = parse_url_output(event.line, event.plugin_name)
                if record and record["type"] == "Snapshot":
                    await owner.discover([record])
                    return
            await owner.on_ProcessStdoutEvent(event)

    async def result(self, event: events.ArchiveResultEvent) -> None:
        if owner := self.by_id.get(event.snapshot_id):
            await owner.on_ArchiveResultEvent(event)

    def parked(self) -> int:
        # A PDF waiting for staticfile has no early process to wait for.
        # Keep charging the slot while a launch or download is outstanding.
        return sum(
            not service.wget_pending and not service.held and service.hooks[0][0].name == "chrome"
            for service in self.waiting.get("chrome", {})
        )

    def wake(self, name: str) -> None:
        # Re-evaluate at dispatch time. wget can finish while a page waits
        # for Chrome. Dict insertion order breaks ties in arrival order.
        waiting = self.waiting[name]
        if waiting and not self.slots[name].locked():
            # Restore FIFO priority halfway through the attempt budget so
            # a continuing stream of new URLs cannot starve saved pages.
            now = asyncio.get_running_loop().time()

            def priority(service):
                # A JS shell is a better candidate for rendering than a connection failure.
                if now >= service.promote_at:
                    return 0
                return 3 if service.useful else 1 if service.thin_html else 2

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
        self.wget_pending = False
        self.thin_html = False
        # Replace abx-dl's per-instance subscriptions with the shared
        # handlers above before dispatching any snapshot work.
        super().close()
        self.prepare = prepare
        self.publish = publish
        queues.by_dir[self.output_dir] = self
        queues.by_id[self.snapshot.id] = self
        self.useful: set[str] = set()
        self.held: set[str] = set()
        self.chrome_background: set[str] = set()
        self.cleaning_up = False
        self.host = (urlsplit(self.url).hostname or "").rstrip(".")
        self.locks: dict[str, asyncio.Lock] = {}
        self.parsers: list[asyncio.Task[None]] = []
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

    async def discover(self, records):
        from archivebox.services.snapshot_service import _load_discovery_context, _project_discovered_snapshots, _read_discovery_outputs

        @sync_to_async
        def project():
            context = _load_discovery_context(self.snapshot.id)
            if not context:
                return []
            snapshot, _ = context
            created = _project_discovered_snapshots(context, _read_discovery_outputs(context, records))
            self.queues.full = not snapshot.crawl.has_remaining_snapshot_capacity()
            return created

        if not self.queues.full and self.snapshot.depth < self.queues.depth and await project():
            self.queues.refill.set()

    async def parse(self, path: Path) -> None:
        # The hook changes cwd on import. Only the regular final invocation
        # owns urls.jsonl and merges all inputs, including later browser data.
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(Path(__file__).with_name("parse_html.py")),
            str(path),
            self.url,
            env={**os.environ, "SNAP_DIR": str(self.output_dir)},
            stdout=asyncio.subprocess.PIPE,
        )
        assert proc.stdout
        try:
            # read() returns immediately with available bytes. Project lines
            # already in the pipe together, never wait for a batch to fill.
            pending = b""
            while chunk := await proc.stdout.read(16384):
                if self.queues.full:
                    return
                *lines, pending = (pending + chunk).split(b"\n")
                if lines:
                    await self.discover([record for line in lines if (record := parse_url_output(line.decode(), "parse_html_urls"))])
            if await proc.wait():
                raise RuntimeError(f"parse_html_urls exited {proc.returncode} reading {path}")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()

    def primary_html(self, event: events.ArchiveResultEvent) -> Path | None:
        # Only the inventoried primary document is a page. Page requisites
        # can include unrelated frames and must not expand the crawl.
        path = self.output_dir / event.output_str
        for output in event.output_files:
            base = self.output_dir if getattr(output, "root_relative", False) else self.output_dir / event.plugin
            if not output.size or base / output.path != path:
                continue
            if output.mimetype != "text/html" and path.suffix.lower() not in {".html", ".htm"}:
                return None
            if event.plugin == "wget":
                # --backup-converted preserves the original hrefs before
                # --convert-links replaces them with local mirror filenames.
                path = next((p for p in (Path(str(path) + ".orig"), path.with_suffix(".orig")) if p.is_file()), path)
            path = path.resolve(strict=True)
            path.relative_to(self.output_dir.resolve())
            return path
        return None

    async def on_ArchiveResultEvent(self, event: events.ArchiveResultEvent) -> None:
        await super().on_ArchiveResultEvent(event)
        useful = event.status == "succeeded" and any(output.size for output in event.output_files)
        discover = not self.queues.full and self.snapshot.depth < self.queues.depth and "parse_html_urls" in self.catalog
        if useful and (event.plugin == "wget" or discover) and (path := self.primary_html(event)):
            if discover:
                self.parsers.append(asyncio.create_task(self.parse(path)))
            if event.plugin == "wget":
                useful = await asyncio.to_thread(useful_html, path)
                self.thin_html = not useful
        if event.plugin not in {"wget", "git", "ytdlp"}:
            return
        if useful:
            self.useful.add(event.plugin)
        else:
            self.useful.discard(event.plugin)

    async def on_ProcessCompletedEvent(self, event: events.ProcessCompletedEvent) -> None:
        # Release on exit, not background readiness. A cancelled command
        # can start a replacement directly, so retain its slot for retries.
        if not event.cancelled and event.plugin_name in self.held and Path(event.output_dir) == self.output_dir / event.plugin_name:
            if event.plugin_name == "chrome":
                self.chrome_background.discard(event.hook_name)
                # The tab may close long before cleanup finishes waiting
                # for an unrelated download. Admit the next page immediately.
                if self.cleaning_up and not self.chrome_background:
                    self.release("chrome")
            else:
                self.release(event.plugin_name)
                if event.plugin_name == "wget":
                    self.wget_pending = False
                    if self in self.queues.waiting.get("chrome", {}):
                        self.queues.refill.set()
        await super().on_ProcessCompletedEvent(event)

    async def on_SnapshotCleanupEvent(self, event: events.SnapshotCleanupEvent) -> None:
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
        await asyncio.gather(*self.parsers)
        # If a launch already failed, cancellation above cannot undo it.
        # Report the failure after the other processes have been drained.
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    def can_start_early(self, plugin: Plugin, hook: Hook) -> bool:
        # Keep the staticfile shortcut for obvious document downloads.
        # For web pages, wget can run before the optional trailer hint from
        # headers. Chrome still captures the real response and its headers.
        if plugin.name not in {"git", "wget", "ytdlp"} or plugin.name not in self.queues.slots:
            return False
        if "staticfile" in self.catalog:
            if plugin.name == "ytdlp":
                return False
            # A .gz suffix can signal an attachment even with no known MIME type.
            mime, encoding = mimetypes.guess_type(urlsplit(self.url).path)
            if plugin.name == "wget" and (encoding or mime not in (None, "text/html", "application/xhtml+xml")):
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

        def start_downloads(event: events.SnapshotEvent, *, wget_only: bool) -> None:
            for owner, command in self.hooks:
                if (owner.name == "wget") == wget_only and self.can_start_early(owner, command):
                    if wget_only:
                        self.wget_pending = True
                    self.launches[command.full_name] = asyncio.create_task(launch(event, owner, command))

        async def launch(event: events.SnapshotEvent, owner: Plugin, command: Hook) -> None:
            name = owner.name
            if name in self.queues.slots and name not in self.held:
                # A disabled hook emits no completion to wake the next URL.
                if await self._runnable_hook_config(owner, command) is None:
                    return
                await self.queues.acquire(name, self)
                self.held.add(name)
                if name == "chrome" and command is self.hooks[0][1]:
                    start_downloads(event, wget_only=False)
            if name == "chrome" and command.is_background:
                self.chrome_background.add(command.name)
            await handler(owner, command, patterns, stop)(event)

        async def run(event: events.SnapshotEvent) -> None:
            if hook is self.hooks[0][1]:
                # Start independent producers under the same SnapshotEvent.
                # A full yt-dlp queue must not hold up wget or Chrome.
                start_downloads(event, wget_only=True)
                # While queued for a tab only wget consumes a process. Start
                # the remaining downloads as soon as the tab slot is granted.
                if plugin.name != "chrome" or "chrome" not in self.queues.slots:
                    start_downloads(event, wget_only=False)
            # Rejoin at each original readiness barrier, before any consumer
            # relying on that producer. The hook executes exactly once.
            task = self.launches.pop(hook.full_name, None)
            if task is not None:
                await task
            else:
                await launch(event, plugin, hook)

        return run
