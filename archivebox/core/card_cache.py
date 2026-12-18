"""Reuse anonymous public card documents while the collection is unchanged."""

import asyncio
import os
import re
import sqlite3
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic

from django.conf import settings
from django.utils.cache import has_vary_header

from archivebox.core.replay_timing import active_replay_http_span


_CARD = re.compile(r"/_card/[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}")
_QUERY = re.compile(rb"(?:_abx_thumbnail=1&)?_abx_rev=[a-zA-Z0-9._-]+|_abx_thumbnail=1|")
# Never keep credentials in the key, even for hosts that strip cookies before
# serving public content. Conditional requests and cache directives go to Django.
_HEADERS = frozenset(
    b"host user-agent accept accept-encoding accept-language connection referer origin priority upgrade-insecure-requests "
    b"sec-fetch-site sec-fetch-mode sec-fetch-dest sec-fetch-user sec-ch-ua sec-ch-ua-mobile sec-ch-ua-platform "
    b"x-forwarded-host x-forwarded-proto x-forwarded-for cf-connecting-ip cf-ipcountry cf-visitor cf-ray cf-warp-tag-id cdn-loop".split(),
)


def _key(scope):
    if scope["type"] != "http" or scope["method"] != "GET" or not _CARD.fullmatch(scope["path"]):
        return None
    # A cache hit bypasses Django entirely. Middleware that permits streaming
    # can still change headers or access, so allow only the bundled observer
    # under its original and current module paths.
    middleware = tuple(settings.MIDDLEWARE)
    builtin = settings.BUILTIN_MIDDLEWARE
    query = scope.get("query_string", b"")
    if (
        scope.get("root_path")
        or scope.get("raw_path") != scope["path"].encode()
        or len(query) > 256
        or not _QUERY.fullmatch(query)
        or settings.DEBUG
        or settings.CUSTOM_TEMPLATES_ENABLED
        or middleware
        not in (
            builtin,
            (*builtin, "abx_plugins.plugins.sentry.app.RequestAttributesMiddleware"),
            (*builtin, "abx_plugins.plugins.sentry.middleware.RequestAttributesMiddleware"),
        )
        or settings.DATABASES["default"]["ENGINE"] != "archivebox.core.sqlite_backend"
    ):
        return None
    headers = scope["headers"]
    if len(headers) > 48 or any(name not in _HEADERS for name, _ in headers) or sum(len(v) for _, v in headers) > 8192:
        return None
    hosts = [value for name, value in headers if name == b"host"]
    if len(hosts) != 1 or not re.match(rb"snap-[0-9a-f]{12}\.", hosts[0]):
        return None
    # Cloudflare assigns a fresh request ID on every fetch. Preserve all
    # representation inputs, including host, proxy scheme and crawler identity.
    # A proxy can reorder different header names. Keep duplicate values in
    # wire order, just as Django does when combining them.
    ordered = sorted(((k, v) for k, v in headers if k != b"cf-ray"), key=lambda pair: pair[0])
    return scope["scheme"], scope["path"], query, tuple(ordered)


class CardCache:
    def __init__(self, application):
        self.application = application
        self.entries = OrderedDict()
        self.pending = {}
        self.batch_key = self.batch = None
        self.reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="card-cache")
        self.connection = self.identity = self.check = None
        self.generation = 0

    def _read_version(self):
        # data_version is relative to one connection. A dedicated read-only
        # connection observes *every* commit from Django, including bulk edits,
        # permission changes, and writes by other workers. Never hold a read
        # transaction between calls or let a busy DB stall the event loop.
        try:
            path = Path(settings.DATABASES["default"]["NAME"])
            info = path.stat()
            identity = (os.getpid(), path, info.st_dev, info.st_ino)
            if self.connection is None or self.identity != identity:
                if self.connection is not None:
                    self.connection.close()
                self.connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
                self.identity = identity
                self.generation += 1
            return self.generation, self.connection.execute("PRAGMA data_version").fetchone()[0]
        except (OSError, sqlite3.Error, ValueError):
            self.connection = None
            return None

    async def _check(self):
        # Share one check among requests already waiting on this event-loop
        # turn. Later arrivals must never join a read started before they arrived.
        self.check = None
        return await asyncio.get_running_loop().run_in_executor(self.reader, self._read_version)

    async def _version(self):
        if self.check is None:
            self.check = asyncio.create_task(self._check())
        return await asyncio.shield(self.check)

    async def __call__(self, scope, receive, send):
        key = _key(scope)
        if key is None:
            return await self.application(scope, receive, send)

        started = monotonic()
        # A single render can satisfy a burst of identical requests. If that
        # response was private, failed, or raced a commit, let all waiters run
        # normally instead of serializing a queue of uncacheable requests.
        for waited in (False, True):
            version = await self._version()
            if version is None:
                return await self.application(scope, receive, send)
            entry = self.entries.get(key)
            if entry is not None:
                saved, created, headers, body, attributes = entry
                age = int(monotonic() - created)
                if version == saved and age < 60:
                    self.entries.move_to_end(key)
                    if span := active_replay_http_span():
                        span.set_attributes(attributes)
                    timing = f"card_cache;dur={(monotonic() - started) * 1000:.1f}".encode()
                    current = [*headers, (b"age", str(age).encode()), (b"server-timing", timing)]
                    await send({"type": "http.response.start", "status": 200, "headers": current})
                    await send({"type": "http.response.body", "body": body})
                    return
                del self.entries[key]

            if waited:
                return await self.application(scope, receive, send)
            pending = self.pending.get(key)
            if pending is None:
                break
            await pending.wait()

        if len(self.pending) >= 128:
            return await self.application(scope, receive, send)
        self.pending[key] = asyncio.Event()
        # The cards in one page have different result IDs and revisions, but
        # share the same snapshot and Memento links. Reuse those reads only
        # across overlapping GETs with identical origin, headers and DB version.
        batch_key = (version, scope["scheme"], key[-1])
        if self.batch_key != batch_key:
            self.batch_key, self.batch = batch_key, {}
        captured = []
        try:
            await self.application({**scope, "archivebox.card_response": captured, "archivebox.card_batch": self.batch}, receive, send)
            if captured:
                # Record the version *before* authorization. A commit during
                # rendering makes the entry unusable even to waiting clients.
                self.entries[key] = (version, started, *captured)
                if len(self.entries) > 128:
                    self.entries.popitem(last=False)
        finally:
            self.pending.pop(key).set()
            if not self.pending:
                self.batch_key = self.batch = None


def capture_card(request, response):
    captured = request.scope.get("archivebox.card_response")
    if (
        captured is None
        or response.status_code != 200
        or response.streaming
        or response.cookies
        or response.has_header("Set-Cookie")
        or getattr(request, "archivebox_cache_policy", None) != "public"
        or not getattr(request, "archivebox_snapshot", None)
        or request.archivebox_config.REVERSE_PROXY_WHITELIST
        or request._archivebox_config_machine is None
        or response.get("Cache-Control") != "public, max-age=60, stale-while-revalidate=300"
        or not response.has_header("Content-Security-Policy")
        or has_vary_header(response, "*")
        or has_vary_header(response, "CF-Ray")
    ):
        return
    headers = [(k.encode("ascii"), v.encode("latin1")) for k, v in response.items() if k.lower() != "server-timing"]
    if len(response.content) + sum(len(k) + len(v) for k, v in headers) <= 128 * 1024:
        # Copy only the public replay attributes. Never retain a request,
        # user, span, or lazily loaded model on behalf of a later visitor.
        snapshot = vars(request.archivebox_snapshot)
        attributes = {
            name: str(snapshot[field])
            for field, name in (("id", "snapshot.id"), ("crawl_id", "crawl.id"), ("url", "snapshot.url"), ("title", "snapshot.title"))
            if snapshot.get(field) is not None
        }
        captured.extend((headers, response.content, attributes))
