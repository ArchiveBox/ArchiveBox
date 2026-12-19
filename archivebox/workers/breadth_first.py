"""Per-crawl queues for urls-all-at-once."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import socket
import ssl
import sys
from contextlib import nullcontext
from html.parser import HTMLParser
from heapq import nlargest
from io import BytesIO
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies_environment
from weakref import WeakValueDictionary

import urllib3
from PIL import Image
from asgiref.sync import sync_to_async
from django.core.cache import caches
from abx_dl import events
from abx_dl.models import Hook, Plugin
from abx_dl.services.snapshot_service import SnapshotService

from archivebox.plugins.url_outputs import parse_url_output


class Page(HTMLParser):
    title = cover = tag = ""
    length = 0

    def handle_starttag(self, tag, attrs):
        self.tag = tag
        fields = dict(attrs)
        key = (fields.get("property") or fields.get("name") or "").lower()
        if tag == "meta" and key in {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}:
            self.cover = self.cover or fields.get("content") or ""
        if tag == "script" and fields.get("type") == "application/ld+json":
            self.tag = "jsonld"

    def handle_endtag(self, tag):
        self.tag = ""

    def handle_data(self, data):
        if self.tag == "title" and not self.title:
            self.title = " ".join(data.split())
        elif self.tag == "jsonld" and not self.cover:
            # The first image may be a URL, a list, or a schema.org ImageObject.
            def read_image(item):
                value = item.get("image") or item.get("thumbnailUrl") or item.get("primaryImageOfPage")
                if not value and item.get("@type") == "ImageObject" and not self.cover:
                    value = item
                if isinstance(value, list) and value:
                    value = value[0]
                if isinstance(value, dict):
                    value = value.get("url") or value.get("contentUrl")
                if isinstance(value, str):
                    self.cover = value
                return item

            try:
                json.loads(data, object_hook=read_image)
            except json.JSONDecodeError as error:
                logging.getLogger(__name__).warning("Invalid JSON-LD: %s", error)
        elif self.tag not in {"script", "style", "jsonld"}:
            self.length += len(" ".join(data.split()))


def sample_html(path):
    page = Page()
    with path.open("rb") as file:
        page.feed(file.read(256 * 1024).decode("utf-8", errors="replace"))
    errors = "captcha|just a moment|client challenge|access denied|403 forbidden|404 not found|checking your browser"
    if re.search(errors, page.title, re.I):
        page.title, page.length = "", 0
    return page


def largest_image(root, event, cover):
    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    # Headers only, off the bus. Bound work on large mirrors and reject
    # tracking pixels and long sprite strips before they replace a favicon.
    target = urlsplit(cover)
    images = (f for f in event.output_files if f.size and f.mimetype.startswith("image/"))
    best, path = (0, 0), ""
    for file in nlargest(12, images, key=lambda f: (f.path == target.netloc + target.path, f.size)):
        relative = file.path if getattr(file, "root_relative", False) else f"{event.plugin}/{file.path}"
        area = file.size
        if file.mimetype != "image/svg+xml":
            try:
                with resolve_contained_file(root, relative) as (source, _), Image.open(source) as img:
                    w, h = img.size
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
            if min(w, h) < 12 or max(w, h) > 6 * min(w, h):
                continue
            area = w * h
        featured = event.plugin == "seo" or file.path == target.netloc + target.path
        rank = (4 if featured else 0 if "favicon" in relative.lower() else 2, area)
        if rank > best:
            best, path = rank, relative
    return best, path


def web_page(url):
    # A .gz suffix can signal an attachment even with no known MIME type.
    mime, encoding = mimetypes.guess_type(urlsplit(url).path)
    return not encoding and mime in (None, "text/html", "application/xhtml+xml")


# Loading the system trust store separately for 20 simultaneous TLS
# handshakes can take longer than the actual page reads.
_preview_tls = ssl.create_default_context()


def fetch_cover(url, *, metadata=False, redirects=3):
    # A preview never carries the user's cookies. Pin and check each hop,
    # including redirects, before requesting a page or a public HTTPS image.
    target = urlsplit(url)
    if not target.hostname or target.username is not None or target.port not in (None, 443 if target.scheme == "https" else 80):
        return
    if target.scheme != "https" and not (metadata and target.scheme == "http"):
        return
    if getproxies_environment().keys() & {"http", "https", "all"}:
        return
    address = socket.gethostbyname(target.hostname)
    if not ip_address(address).is_global or ip_address(address).is_multicast:
        return
    if target.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(address, server_hostname=target.hostname, ssl_context=_preview_tls, timeout=2)
    else:
        pool = urllib3.HTTPConnectionPool(address, timeout=2)
    with pool:
        uri = urllib3.util.parse_url(url).request_uri
        with pool.urlopen("GET", uri, headers={"Host": target.hostname}, retries=False, redirect=False, preload_content=False) as response:
            if redirects and (location := response.get_redirect_location()):
                return fetch_cover(urljoin(url, location), metadata=metadata, redirects=redirects - 1)
            if response.status != 200:
                return
            if metadata:
                if "html" not in response.headers.get("Content-Type", ""):
                    return
                page = Page()
                remaining = 256 * 1024
                while remaining and (chunk := response.read1(min(remaining, 16384))):
                    remaining -= len(chunk)
                    page.feed(chunk.decode("utf-8", errors="replace"))
                    if page.cover or b"</head>" in chunk.lower():
                        break
                return page.title[:140], fetch_cover(urljoin(url, page.cover)) if page.cover else ""
            source = BytesIO(response.read(2_000_000, decode_content=False))
    with Image.open(source, formats=("JPEG", "PNG", "WEBP", "GIF", "AVIF")) as image:
        if image.width * image.height <= 8_000_000:
            image.thumbnail((720, 480), Image.Resampling.LANCZOS)
            buf = BytesIO()
            image.convert("RGB").save(buf, "JPEG", quality=88)
            return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


class PluginQueues:
    def __init__(self, bus, depth: int):
        limits = json.loads(os.environ.get("ARCHIVEBOX_BREADTH_FIRST", '{"chrome":2,"wget":12,"git":2,"ytdlp":3}'))
        if not limits or any(type(n) is not int or n < 1 for n in limits.values()) or limits.keys() - {"chrome", "git", "wget", "ytdlp"}:
            raise ValueError("Expected positive concurrency limits for chrome, git, wget or ytdlp")
        self.limits = limits
        self.slots = {name: asyncio.BoundedSemaphore(limit) for name, limit in limits.items()}
        self.waiting: dict[str, dict[BreadthFirstSnapshotService, asyncio.Event]] = {name: {} for name in limits}
        self.by_dir: dict[Path, BreadthFirstSnapshotService] = {}
        self.by_id: dict[str, BreadthFirstSnapshotService] = {}
        self.depth, self.window, self.full = depth, 0, False
        self.refill = asyncio.Event()
        self.previews = {}
        # Recursive pages can download while the parent holds a tab. Still
        # serialize each kind of work per host, without hoarding global slots.
        self.hosts: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

        # One listener per event for the entire crawl. Keep preparation
        # and publication separate to preserve the bus's error boundaries.
        bus.on(events.SnapshotEvent, self.prepare)
        for event in SnapshotService.LISTENS_TO:
            bus.on(event, self.abort if event is events.CrawlAbortEvent else self.route)
        bus.on(events.SnapshotCleanupEvent, self.publish)

    async def warm(self, crawl, ids):
        # Hide installation and shared browser startup behind one page of
        # metadata reads. Only use submitted URLs already admitted by the crawl.
        rows = crawl.snapshot_set.filter(pk__in=ids[:20], status="queued").values_list("id", "url")
        hosts = set()
        async for pk, url in rows:
            host = urlsplit(url).hostname
            if host not in hosts and web_page(url):
                hosts.add(host)
                self.previews[str(pk)] = asyncio.create_task(self.prefetch(str(pk), url))

    async def prefetch(self, pk, url):
        try:
            if result := await asyncio.wait_for(asyncio.to_thread(fetch_cover, url, metadata=True), 4):
                title, image = result
                await caches["thumbnails"].aset(f"live:{pk}", (0, title, image or ""), 3600)
                return title, image or ""
        except (OSError, urllib3.exceptions.HTTPError, ValueError, Image.DecompressionBombError) as error:
            logging.getLogger(__name__).debug("Preview unavailable for %s: %s", pk, error)
        return "", ""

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
        # A PDF waiting for staticfile has no early process to wait for.
        # Keep charging the slot while a launch or download is outstanding.
        return sum(not s.wget_pending and not s.held and s.hooks[0][0].name == "chrome" for s in self.waiting.get("chrome", {}))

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
        self.wget_pending = self.thin_html = self.cleaning_up = False
        # Replace abx-dl's per-instance subscriptions with the shared
        # handlers above before dispatching any snapshot work.
        super().close()
        self.prepare, self.publish = prepare, publish
        queues.by_dir[self.output_dir] = self
        queues.by_id[self.snapshot.id] = self
        self.useful: set[str] = set()
        self.held: set[str] = set()
        self.chrome_background: set[str] = set()
        self.host = (urlsplit(self.url).hostname or "").rstrip(".")
        self.locks: dict[str, asyncio.Lock] = {}
        self.preview = (0, 0)
        self.preview_title = self.preview_path = ""
        if task := queues.previews.pop(self.snapshot.id, None):
            if task.done():
                self.preview_title, self.preview_path = task.result()
                if self.preview_path:
                    self.preview = (3, 0)
            else:
                task.cancel()
        self.cover_urls: set[str] = set()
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
        if event.plugin_name == "wget" and event.line.strip() == "wget download started":
            await self.offer((1, 0), ("wget", "download started"))
        if event.plugin_name.startswith("parse_") and event.line.startswith("{"):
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

    async def parse(self, path: Path) -> None:
        # The hook changes cwd on import. Only the regular final invocation
        # owns urls.jsonl and merges all inputs, including later browser data.
        parser = Path(__file__).with_name("parse_html.py")
        env = {**os.environ, "SNAP_DIR": str(self.output_dir)}
        proc = await asyncio.create_subprocess_exec(sys.executable, "-u", parser, path, self.url, env=env, stdout=asyncio.subprocess.PIPE)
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

    async def offer(self, rank, path, title=""):
        # Results can finish in any order. Compare the source first, then
        # image area within a class. A late request cannot replace a better result.
        if rank <= self.preview and (not title or self.preview_title):
            return
        if rank > self.preview:
            self.preview, self.preview_path = rank, path
        self.preview_title = self.preview_title or title[:140]
        await caches["thumbnails"].aset(f"live:{self.snapshot.id}", (len(self.hooks), self.preview_title, self.preview_path), 3600)

    async def preview_cover(self, url):
        try:
            if cover := await asyncio.to_thread(fetch_cover, url):
                await self.offer((3, len(cover)), cover)
        except (OSError, urllib3.exceptions.HTTPError, ValueError, Image.DecompressionBombError) as error:
            logging.getLogger(__name__).warning("Preview image unavailable for %s: %s", self.snapshot.id, error)

    async def on_ArchiveResultEvent(self, event: events.ArchiveResultEvent) -> None:
        await super().on_ArchiveResultEvent(event)
        useful = event.status == "succeeded" and any(output.size for output in event.output_files)
        if useful:
            discover = not self.queues.full and self.snapshot.depth < self.queues.depth and "parse_html_urls" in self.catalog
            title = cover = ""
            if (discover or self.preview[0] < 3 or event.plugin == "wget") and (path := self.primary_html(event)):
                if discover:
                    self.early_tasks.append(asyncio.create_task(self.parse(path)))
                page = await asyncio.to_thread(sample_html, path)
                title = page.title
                if event.plugin == "wget":
                    useful = page.length >= 500
                    self.thin_html = not useful
                if page.cover:
                    cover = urljoin(self.url, page.cover)
            # A single manifest may deliver all the intermediate choices at
            # once. Publish just its best image, then race the metadata URL.
            if event.plugin == "screenshot":
                self.preview = (5, 0)
            elif self.preview[0] < 3 or event.plugin == "seo":
                best, image = await asyncio.to_thread(largest_image, self.output_dir, event, cover)
                await self.offer(best, image, title)
            if cover and self.preview[0] < 3 and cover not in self.cover_urls and "seo" in self.catalog:
                self.cover_urls.add(cover)
                self.early_tasks.append(asyncio.create_task(self.preview_cover(cover)))
        if event.plugin in {"wget", "git", "ytdlp"}:
            # A failed exit may correct an earlier successful result.
            (self.useful.add if useful else self.useful.discard)(event.plugin)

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
        if event.plugin_name == "wget" and not event.cancelled:
            # Wget flushes stderr at exit. Never publish raw URLs, headers,
            # credentials or local paths from its log, even on public pages.
            codes = re.findall(r"awaiting response\.\.\. (\d{3})", event.stderr)
            lines = ["wget", *(f"HTTP {code}" for code in codes[:1]), f"exit {event.exit_code}"]
            await self.offer((1, 1), tuple(lines))
        await super().on_ProcessCompletedEvent(event)

    async def on_SnapshotCleanupEvent(self, event: events.SnapshotCleanupEvent) -> None:
        # An abort, failed earlier hook or size limit can skip a launch's
        # original position. Never spawn another writer after cleanup starts.
        self.cleaning_up = True
        for task in self.launches.values():
            task.cancel()
        outcomes = await asyncio.gather(*self.launches.values(), return_exceptions=True)
        await super().on_SnapshotCleanupEvent(event)
        self.release("chrome")
        await asyncio.gather(*self.early_tasks)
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
            if plugin.name == "wget" and not web_page(self.url):
                return False
        cfg = plugin.config
        waits = cfg.required_plugins or cfg.wait_for_background_cleanup or cfg.hook_wait_for_output_groups or cfg.input_url_patterns
        return hook.is_background and len(plugin.filter_hooks("Snapshot")) == 1 and not waits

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
            await (task or launch(event, plugin, hook))

        return run
