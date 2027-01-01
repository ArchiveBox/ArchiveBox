"""Limit concurrent HTTP requests per web worker."""

import asyncio
import io
import json
import logging
import os
import random
import time
from collections import deque
from contextvars import copy_context
from html import escape

from asgiref.sync import sync_to_async

from archivebox.core.health import is_liveness_request
from archivebox.core.snapshot_timing import serve_snapshot_request
from archivebox.misc.file_lookup import FileLookupWorkers

DEFER_BUFFERED_RESPONSE = "archivebox.defer_buffered_response"
MAX_DEFERRED_RESPONSE_BYTES = 64 * 1024
_SAVE_API_ROUTES = {("POST", "/api/v1/cli/add"), ("GET", "/api/v1/personas/personas")}


def _offers_credential(scope, api):
    names = {b"authorization", b"x-archivebox-api-key"} if api else {b"cookie"}
    return any(name in names for name, _ in scope.get("headers", ())) or (api and b"api_key" in scope.get("query_string", b""))


@sync_to_async(thread_sensitive=False)
def _has_save_authorization(scope, api):
    from django.conf import settings
    from django.core.exceptions import SuspiciousOperation
    from django.core.handlers.asgi import ASGIRequest
    from django.db import DatabaseError, connections
    from django.http import HttpResponse

    # Only classify capacity: the untouched ASGI scope still goes through
    # normal authorization, host routing, request validation and CSRF.
    try:
        request = ASGIRequest(scope, io.BytesIO())
        request.get_host()
        if api:
            from ninja.errors import HttpError

            from archivebox.api.auth import API_AUTH_METHODS

            for authenticate in API_AUTH_METHODS:
                try:
                    if user := authenticate(request):
                        return user.is_active
                except HttpError:
                    return False
            return False

        from django.contrib.auth import get_user
        from django.contrib.sessions.middleware import SessionMiddleware

        if not request.COOKIES.get(settings.SESSION_COOKIE_NAME):
            return False
        SessionMiddleware(lambda request: HttpResponse()).process_request(request)
        user = get_user(request)
        return user.is_authenticated and user.is_active
    except (SuspiciousOperation, DatabaseError):
        return False
    finally:
        # This isolated, bounded probe runs outside Django's request lifecycle.
        connections.close_all()


class _BufferedResponse:
    def __init__(self, ordinary_full, pending):
        self._ordinary_full = ordinary_full
        self.pending = pending
        self.headers_buffered = False
        self._messages = []
        self._context = None
        self._enabled = self._discarded = self._stream_end = False
        self._remaining_body_bytes = 0
        self._status = None

    def defer(self, *, stream_end=False, content_length=0, status=None):
        self._enabled = True
        self._stream_end = stream_end
        self._remaining_body_bytes = content_length
        self._status = status

    def discard(self):
        self._messages.clear()
        self._context = None
        self.pending.pop(id(self), None)
        self._discarded = True

    def receive(self, receive):
        async def read():
            message = await receive()
            # A slow upload is client time. Only count time waiting for the
            # server after the entire request has arrived, until first headers.
            if message["type"] == "http.disconnect":
                self.pending.pop(id(self), None)
            elif not message.get("more_body", False):
                self.pending[id(self)] = time.monotonic()
            return message

        return read

    def _hold(self, message):
        # A page can trigger file requests as soon as the client sees it. When
        # full, keep only the part that signals completion until Django exits.
        if message["type"] == "http.response.start":
            if message.get("trailers"):
                self._enabled = False
            elif not self._stream_end:
                self.headers_buffered = self._ordinary_full()
                return self.headers_buffered
            elif self._remaining_body_bytes:
                # Middleware can change the status or length after the view.
                length = next((v for k, v in message["headers"] if k.lower() == b"content-length"), None)
                if message["status"] != self._status or length != str(self._remaining_body_bytes).encode():
                    self._remaining_body_bytes = 0
            return False
        if message["type"] != "http.response.body":
            return False
        size = len(message.get("body", b""))
        final = not message.get("more_body")
        if not self._stream_end:
            return self.headers_buffered and final and size <= MAX_DEFERRED_RESPONSE_BYTES
        if self._messages:
            return final and not size
        # A fixed-length client finishes at the last byte, before Django sends
        # its final empty frame. Capacity may have changed since the headers.
        self._remaining_body_bytes -= size
        complete = final or (size and self._remaining_body_bytes == 0)
        return complete and size <= MAX_DEFERRED_RESPONSE_BYTES and self._ordinary_full()

    def wrap(self, send):
        async def capture(message):
            if self._discarded:
                return
            if message["type"] == "http.response.start":
                self.pending.pop(id(self), None)
            if self._enabled and self._hold(message):
                if not self._messages:
                    # Uvicorn logs on send, after middleware releases its trace.
                    self._context = copy_context()
                self._messages.append(message)
                return
            if self._messages:
                # Middleware turned a bounded response into a stream.
                self._enabled = False
                await self.flush(send)
            await send(message)

        return capture

    async def flush(self, send):
        if not self._messages:
            return
        messages, self._messages = self._messages, []

        async def deliver():
            for message in messages:
                await send(message)

        await asyncio.create_task(deliver(), context=self._context)


class HTTPAdmission:
    """Reject excess HTTP work before Django creates a request thread.

    Keep the slot through body delivery and cleanup: reads can stay blocked on
    archive storage even after headers have gone out or the client disconnects.
    Each Uvicorn worker runs on one event loop, so check and reserve before any
    await. Reserve one slot for authenticated submissions and their native Persona lookup.
    """

    def __init__(self, application, max_active=None):
        from archivebox.core.staticfiles import StaticAssetCache
        from archivebox.workers.resource_admission import resource_admission

        workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
        self._file_lookup_workers = FileLookupWorkers(workers)
        self.application = StaticAssetCache(application)
        self.active = 0
        self.save_active = False
        self.resource_sample = None
        self.pending = resource_admission.pending
        self.started_at = time.monotonic()
        # One bucket per second bounds accounting at 60 entries even during
        # overload. Count arrivals (including cached assets) and gate rejections,
        # never response completions, so slow bodies cannot skew the denominator.
        self.recent = deque(maxlen=60)
        if max_active is None:
            max_active = resource_admission.http_request_limit(workers, self.active)
            self.resource_sample = resource_admission.http_sample
            logging.getLogger("uvicorn.error").info("HTTP request limit: total=%s workers=%d", max_active, workers)
        self.max_active = max_active

    def _request_bucket(self):
        second = int(time.monotonic())
        while self.recent and self.recent[0][0] <= second - 60:
            self.recent.popleft()
        if not self.recent or self.recent[-1][0] != second:
            self.recent.append([second, 0, 0])
        self.recent[-1][1] += 1
        return self.recent[-1]

    def _rejection_body(self, scope, limit, sample):
        now = time.monotonic()
        received = sum(bucket[1] for bucket in self.recent)
        rejected = sum(bucket[2] for bucket in self.recent)
        resources = None
        memory_gaps = {}
        if sample is not None:
            resources = dict(sample)
            memory_gaps = resources.pop("_memory_headroom_gaps", {})
            resources.pop("_io_stalled")
            resources["sample_age_seconds"] = round(max(0, now - resources.pop("sampled_at")), 1)
        reason = "All request slots are in use."
        if self.active < limit:
            reason = "The last slot is reserved for authenticated saves."
        cause = resources and resources["limiting_resource"]
        if cause:
            reason = f"{cause[0].upper()}{cause[1:]}. {reason}"
        data = {
            "detail": reason,
            "scope": "web worker",
            "active": self.active,
            "limit": limit,
            "ordinary_limit": max(1, limit - 1),
            "save_active": self.save_active,
            "recent": {
                "window_seconds": 60,
                "observed_seconds": round(min(60, now - self.started_at), 1),
                "received": received,
                "rejected": rejected,
                "rejected_percent": round(100 * rejected / received, 1) if received else 0,
            },
            "resources": resources,
        }
        # One log per burst. Keep host and container limits out of public responses.
        if rejected == 1:
            logging.getLogger("uvicorn.error").info(
                "HTTP request rejected: pid=%d limit=%d active=%d resources=%s",
                os.getpid(),
                limit,
                self.active,
                {**(resources or {}), **memory_gaps},
            )
        accept = b",".join(value for name, value in scope.get("headers", ()) if name == b"accept")
        if scope["path"].startswith("/api/") or b"application/json" in accept:
            return json.dumps(data).encode(), b"application/json; charset=utf-8"

        rows = {
            "Active requests": f"{self.active} of {limit}",
            "Requests rejected in the last minute": f"{rejected} of {received} ({data['recent']['rejected_percent']:.1f}%)",
        }
        if b"text/html" not in accept:
            return (
                f"429 — HTTP request limit reached. {reason}\nThis web worker\n"
                + "\n".join(f"{key}: {value}" for key, value in rows.items())
                + "\n"
            ).encode(), b"text/plain; charset=utf-8"
        # Self-contained HTML avoids template/DB/filesystem work and extra asset
        # requests exactly when the worker has no capacity. Only fixed labels
        # and aggregate values are exposed, never URLs, users or credentials.
        table = "".join(f"<tr><th scope='row'>{escape(key)}</th><td>{escape(value)}</td></tr>" for key, value in rows.items())
        body = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>429 — ArchiveBox</title><link rel="icon" href="data:,">
<style>:root{{color-scheme:light dark}}*{{box-sizing:border-box}}body{{font:16px/1.5 system-ui,sans-serif;margin:0;padding:clamp(16px,4vw,48px);background:light-dark(#f5f6f8,#16181d);color:light-dark(#242930,#e4e8ef)}}main{{max-width:600px;margin:auto;background:light-dark(white,#22262d);padding:clamp(20px,4vw,40px);border-radius:12px}}h1{{font-size:28px;line-height:1.2;margin:8px 0 20px}}h2{{font-size:18px;margin-top:28px}}p{{margin:12px 0}}table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{text-align:left;vertical-align:top;padding:10px 0;border-top:1px solid light-dark(#e4e7ec,#3b414b);overflow-wrap:anywhere}}th{{width:60%;padding-right:16px;font-weight:500}}small{{letter-spacing:.06em}}</style>
<main><small>ARCHIVEBOX · 429</small><h1>HTTP request limit reached</h1><p>{escape(reason)}</p>
<p>Try again in a few seconds.</p><h2>This web worker</h2><table>{table}</table></main></html>"""
        return body.encode(), b"text/html; charset=utf-8"

    def _ordinary_full(self):
        if self.max_active is None:
            return False
        return self.active >= self.max_active or self.active - self.save_active >= max(1, self.max_active - 1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.application(scope, receive, send)
        bucket = self._request_bucket()
        # Liveness is answered without opening a request body or consulting
        # collection state, so an active snapshot must not make the probe fail.
        if is_liveness_request(scope):
            return await self.application(scope, receive, send)
        # A completed, bounded public asset needs no request thread or storage
        # work. Slow archive reads must not prevent the UI loading its CSS/JS.
        if await self.application.send_cached(scope, send):
            return
        # Handle bounded installed assets before they can take the last
        # ordinary slot from a page or its useful action on a cold worker.
        if self.max_active is not None:
            handled, receive = await self.application.serve_installed_asset(scope, receive, send, self)
            if handled:
                return

        # Leave one slot for saving without relaxing the ordinary HTTP limit.
        # At the one-slot floor both classes still need to make progress.
        if not self._ordinary_full():
            buffered = _BufferedResponse(self._ordinary_full, self.pending)
            scope = {**scope, DEFER_BUFFERED_RESPONSE: buffered.defer}
            self.active += 1
            try:
                if scope["method"] in {"GET", "HEAD"}:
                    result = await serve_snapshot_request(
                        self.application,
                        scope,
                        buffered.receive(receive),
                        send,
                        buffered,
                        self._file_lookup_workers,
                    )
                else:
                    result = await self.application(scope, buffered.receive(receive), buffered.wrap(send))
            finally:
                self.pending.pop(id(buffered), None)
                self.active -= 1
            await buffered.flush(send)
            return result

        route = (scope["method"], scope["path"])
        # A resource sample can change the limit during the authorization
        # check. Report the limit that actually rejected this request.
        limit, sample = self.max_active, self.resource_sample
        assert limit is not None
        api = route in _SAVE_API_ROUTES
        browser_save = route == ("POST", "/add/")
        if (api or browser_save) and not self.save_active and self.active < max(2, limit) and _offers_credential(scope, api):
            # Claim before the first await so unverified credentials cannot
            # trigger an unbounded number of database lookups during overload.
            self.save_active = True
            self.active += 1
            try:
                if await _has_save_authorization(scope, api):
                    return await self.application(scope, receive, send)
            finally:
                self.active -= 1
                self.save_active = False

        bucket[2] += 1
        body, content_type = self._rejection_body(scope, limit, sample)
        headers = [
            (b"content-type", content_type),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"retry-after", str(random.randint(1, 3)).encode("ascii")),
        ]
        # Do not read rejected uploads or retain their keepalive socket.
        # Closing HTTP/1 also prevents queued pipelined work from entering.
        if scope.get("http_version", "1.1").startswith("1."):
            headers.append((b"connection", b"close"))
        await send({"type": "http.response.start", "status": 429, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
