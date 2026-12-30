"""Keep replay bursts from exhausting the shared web worker."""

from typing import cast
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
from archivebox.core.replay_timing import (
    REPLAY_PREHEADER_BUILT,
    REPLAY_PREHEADER_CANCELLED,
    REPLAY_PREHEADER_OPERATION,
    REPLAY_PREHEADER_TIMEOUT_AT,
    active_replay_http_span,
    record_replay_preheader_timeout,
    replay_io_kernel_wait,
    replay_io_sample,
    replay_io_syscall,
)
from archivebox.misc.replay_open import (
    REPLAY_CASEFOLD_PATH,
    REPLAY_OPEN_FILES,
    REPLAY_SCAN_DIRECTORY,
    REPLAY_SELECT_OUTPUT_ROOT,
    ReplayOpenWorkers,
)
from archivebox.workers.request_activity import REPLAY_PREHEADER_DEADLINE


_REPLAY_PREHEADER_TIMEOUT_SECONDS = 15.0
_SLOW_STORAGE_WAIT_SECONDS = 1.0
_STORAGE_WAIT_LOG_INTERVAL_SECONDS = 10.0
_SLOW_ADMIN_HEADERS_SECONDS = 1.0
_ADMIN_HEADERS_LOG_INTERVAL_SECONDS = 10.0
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
    def __init__(self, ordinary_full, *, admin_started_at=None):
        self._ordinary_full = ordinary_full
        self.admin_started_at = admin_started_at
        self.admin_inner_headers_at = None
        self.headers_buffered = False
        self._pending = []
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
        self._pending.clear()
        self._context = None
        self._discarded = True

    def wrap(self, send):
        async def capture(message):
            if self._discarded:
                return
            kind = message["type"]
            if kind == "http.response.start" and self.admin_started_at is not None:
                self.admin_inner_headers_at = time.monotonic()
            if kind == "http.response.start" and self._enabled and not self._stream_end:
                # Small responses have to hold their headers to defer completion.
                self._enabled = self._ordinary_full()
            if self._enabled:
                if self._stream_end:
                    # Let callers read earlier chunks without waiting on cleanup,
                    # but check capacity at completion: resource sampling can
                    # reduce the worker to one ordinary slot after headers.
                    if kind == "http.response.start":
                        if message.get("trailers"):
                            self._enabled = False
                        elif self._remaining_body_bytes:
                            length = next((value for name, value in message["headers"] if name.lower() == b"content-length"), None)
                            if message["status"] != self._status or length != str(self._remaining_body_bytes).encode("ascii"):
                                self._remaining_body_bytes = 0
                    elif kind == "http.response.body":
                        size = len(message.get("body", b""))
                        final = not message.get("more_body")
                        if self._remaining_body_bytes > 0:
                            self._remaining_body_bytes -= size
                            # Clients can finish at Content-Length's last byte,
                            # without waiting for Django's empty ASGI frame.
                            if (
                                not final
                                and 0 < size <= MAX_DEFERRED_RESPONSE_BYTES
                                and self._remaining_body_bytes == 0
                                and self._ordinary_full()
                            ):
                                self._pending.append(message)
                                self._context = copy_context()
                                return
                        if self._pending and (size or not final):
                            self._enabled = False
                            await self.flush(send)
                        elif final and size <= MAX_DEFERRED_RESPONSE_BYTES and (self._pending or self._ordinary_full()):
                            self._pending.append(message)
                            self._context = copy_context()
                            return
                    await send(message)
                    return
                if not self._pending and kind == "http.response.start" and not message.get("trailers"):
                    self.headers_buffered = True
                    self._pending.append(message)
                    # The transport logs the response when it is sent, after
                    # the request middleware has released its trace context.
                    self._context = copy_context()
                    return
                if (
                    len(self._pending) == 1
                    and kind == "http.response.body"
                    and not message.get("more_body")
                    and len(message.get("body", b"")) <= MAX_DEFERRED_RESPONSE_BYTES
                ):
                    self._pending.append(message)
                    return
                # A wrapper can turn a buffered Django response into a stream.
                self._enabled = False
                self._context = None
                await self.flush(send)
            await send(message)

        return capture

    async def flush(self, send):
        pending, self._pending = self._pending, []
        context, self._context = self._context, None
        if not pending:
            return
        delivery = self._deliver(send, pending)
        if context is None:
            await delivery
        else:
            await asyncio.create_task(delivery, context=context)

    @staticmethod
    async def _deliver(send, pending):
        for message in pending:
            await send(message)


class ReplayAdmission:
    """Reject excess HTTP work before Django creates a request thread.

    Keep the slot through body delivery and cleanup: reads can stay blocked on
    archive storage even after headers have gone out or the client disconnects.
    Each Uvicorn worker runs on one event loop, so check and reserve before any
    await. Reserve one slot for authenticated submissions and their native Persona lookup.
    """

    def __init__(self, application, max_active=None):
        from archivebox.core.staticfiles import StaticAssetCache

        workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
        self._replay_open_workers = ReplayOpenWorkers(workers)
        self.application = StaticAssetCache(application)
        self.active = 0
        self.active_static = 0
        self.waiting_static = 0
        self.static_slots = asyncio.Semaphore(2)
        self.save_active = False
        self.resource_sample = None
        self.last_storage_wait_log = float("-inf")
        self.last_admin_headers_log = float("-inf")
        self.started_at = time.monotonic()
        # One bucket per second bounds accounting at 60 entries even during
        # overload. Count arrivals (including cached assets) and gate rejections,
        # never response completions, so slow bodies cannot skew the denominator.
        self.recent = deque(maxlen=60)
        if max_active is None:
            from archivebox.workers.resource_admission import resource_admission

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

    def _rejection_body(self, scope, reason):
        from archivebox.workers.request_activity import pending_replays, replay_disconnect_cleanup, request_stats

        now = time.monotonic()
        assert self.max_active is not None
        families, stages = {}, {}
        for key, count in request_stats.counts().items():
            if count:
                family, stage = key.split(".")
                families[family] = families.get(family, 0) + count
                stages[stage] = stages.get(stage, 0) + count
        received = sum(bucket[1] for bucket in self.recent)
        rejected = sum(bucket[2] for bucket in self.recent)
        resources = None
        memory_gaps = {}
        if self.resource_sample is not None:
            resources = dict(self.resource_sample)
            memory_gaps = resources.pop("_memory_headroom_gaps", {})
            resources.pop("_io_stalled")
            resources["sample_age_seconds"] = round(max(0, now - resources.pop("sampled_at")), 1)
        data = {
            "detail": reason,
            "scope": "web worker",
            "active": self.active,
            "limit": self.max_active,
            "ordinary_limit": max(1, self.max_active - 1),
            "save_active": self.save_active,
            "active_requests": families,
            "request_stages": stages,
            "recent": {
                "window_seconds": 60,
                "observed_seconds": round(min(60, now - self.started_at), 1),
                "received": received,
                "rejected": rejected,
                "rejected_percent": round(100 * rejected / received, 1) if received else 0,
            },
            "resources": resources,
        }
        # The access log alone can't tell why this worker rejected a request.
        # Reuse the response's sample once after a quiet window, not per request.
        logger = logging.getLogger("uvicorn.error")
        if rejected == 1 and logger.isEnabledFor(logging.INFO):
            logger.info(
                "HTTP request rejected: pid=%d limit=%d active=%d save_active=%s active_requests=%s request_stages=%s resources=%s replay_disconnect_cleanup=%s pending_replays=%s",
                os.getpid(),
                self.max_active,
                self.active,
                self.save_active,
                families,
                stages,
                {**resources, **memory_gaps} if resources is not None else None,
                replay_disconnect_cleanup(now),
                pending_replays(now),
            )
        accept = b",".join(value for name, value in scope.get("headers", ()) if name == b"accept")
        if scope["path"].startswith("/api/") or b"application/json" in accept:
            return json.dumps(data).encode(), b"application/json; charset=utf-8"

        rows = {
            "Active requests": f"{self.active} / {self.max_active} total; {data['ordinary_limit']} ordinary slots",
            "Reserved save slot": "In use"
            if self.save_active
            else (
                "Available for an authenticated save request"
                if self.active < max(2, self.max_active)
                else "Unavailable: total request limit reached"
            ),
            "Request activity (HTTP / WebSocket)": ", ".join(f"{name}: {count}" for name, count in families.items()) or "None",
            "Request stages": ", ".join(f"{name}: {count}" for name, count in stages.items()) or "None",
            "Blocked requests (last 60s)": f"{data['recent']['rejected_percent']:.1f}% — {rejected} of {received} arrivals, including cached assets",
            "Observation period": f"{data['recent']['observed_seconds']:.1f}s",
        }
        if resources:
            rows.update(
                {
                    "Limit set by": resources["limiting_resource"] or "Explicit request limit",
                    "CPU capacity": f"{resources['cpu_capacity']:g} cores shared by {resources['workers']} web workers",
                    "CPU utilization": f"{resources['cpu_percent']:.1f}%" if resources["cpu_percent"] is not None else "—",
                    "Memory headroom": f"{resources['memory_headroom_bytes'] / 1024**2:,.0f} MiB after reserve",
                    "Resource pressure": resources["pressure"] or "None detected",
                    "Resource sample age": f"{resources['sample_age_seconds']:.1f}s",
                },
            )
            for resource, percent in resources["pressure_percent"].items():
                label = "CPU waiting (10s)" if resource == "cpu" else f"{resource.upper() if resource == 'io' else 'Memory'} stalls (10s)"
                rows[label] = f"{percent:.2f}%"
        else:
            rows["Resource sample"] = "Unavailable"
        if b"text/html" not in accept:
            return (
                f"429 — {reason}\nThis web worker\n" + "\n".join(f"{key}: {value}" for key, value in rows.items()) + "\n"
            ).encode(), b"text/plain; charset=utf-8"
        # Self-contained HTML avoids template/DB/filesystem work and extra asset
        # requests exactly when the worker has no capacity. Only fixed labels
        # and aggregate values are exposed, never URLs, users or credentials.
        table = "".join(f"<tr><th scope='row'>{escape(key)}</th><td>{escape(value)}</td></tr>" for key, value in rows.items())
        body = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>429 — ArchiveBox</title>
<style>:root{{color-scheme:light dark}}*{{box-sizing:border-box}}body{{font:16px/1.5 system-ui,sans-serif;margin:0;padding:clamp(16px,4vw,48px);background:light-dark(#f5f6f8,#16181d);color:light-dark(#242930,#e4e8ef)}}main{{max-width:780px;margin:auto;background:light-dark(white,#22262d);padding:clamp(20px,4vw,40px);border-radius:12px}}h1{{font-size:28px;line-height:1.2;margin:8px 0 20px}}h2{{font-size:18px;margin-top:28px}}p{{margin:12px 0}}table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{text-align:left;vertical-align:top;padding:10px 0;border-top:1px solid light-dark(#e4e7ec,#3b414b);overflow-wrap:anywhere}}th{{width:43%;padding-right:16px;font-weight:500}}small{{letter-spacing:.06em}}</style>
<main><small>ARCHIVEBOX · 429</small><h1>HTTP request limit reached</h1><p>{escape(reason)}</p>
<p>Please try again shortly.</p><h2>This web worker</h2><table>{table}</table></main></html>"""
        return body.encode(), b"text/html; charset=utf-8"

    def _cold_static_io_available(self):
        # A rolling PSI average can remain high after the disk has recovered.
        return not self.resource_sample or not self.resource_sample["_io_stalled"]

    async def _claim_cold_static_slot(self, receive):
        first = await receive()
        if first["type"] == "http.disconnect":
            return None
        if first["type"] != "http.request" or first.get("body", b"") != b"" or first.get("more_body", False) is not False:
            return None, None

        next_message = asyncio.create_task(receive())
        permit = asyncio.create_task(self.static_slots.acquire())
        admitted = False
        try:
            finished, _ = await asyncio.wait((permit, next_message), return_when=asyncio.FIRST_COMPLETED)
            if next_message in finished:
                return None if next_message.result()["type"] == "http.disconnect" else (None, None)
            await permit
            admitted = True
        finally:
            if not admitted:
                if permit.done() and not permit.cancelled() and permit.exception() is None and permit.result() is True:
                    self.static_slots.release()
                permit.cancel()
                next_message.cancel()
                await asyncio.gather(permit, next_message, return_exceptions=True)

        async def receive_bodyless():
            nonlocal first
            if first is not None:
                message, first = first, None
                return message
            # Once the final empty frame has been accepted, a later body frame
            # is not another request. Do not pass it down into Django's reader.
            await next_message
            return {"type": "http.disconnect"}

        return receive_bodyless, next_message

    def _release_cold_static_slot(self, qualification=None):
        self.active_static -= 1
        self.static_slots.release()
        if qualification is not None and not qualification.cancelled():
            qualification.exception()

    async def _serve_installed_asset(self, scope, asset, receive, send):
        from archivebox.core.staticfiles import MAX_CACHED_ASSET_BYTES, SKIP_ASSET_CACHE

        # Qualification can reject an override or an unexpected request body.
        # Only that bounded probe reads the first two frames; ordinary admission
        # must still see the original request if it is not an installed asset.
        inputs = deque()

        async def take_input():
            message = await receive()
            inputs.append(message)
            return message

        async def ordinary_receive():
            return inputs.popleft() if inputs else await receive()

        self.waiting_static += 1
        try:
            claim = await self._claim_cold_static_slot(take_input)
        finally:
            self.waiting_static -= 1
        if claim is None:
            return True, None
        asset_receive, pending = claim
        if asset_receive is None:
            return False, ordinary_receive

        assert pending is not None
        self.active_static += 1
        qualification = None
        try:
            # Requests can queue behind another asset while I/O pressure grows.
            if not self._cold_static_io_available():
                return False, ordinary_receive
            qualification = asyncio.create_task(self.application.installed_asset_scope(scope, *asset))
            asset_scope = await asyncio.shield(qualification)
            if pending.done():
                return (True, None) if pending.result()["type"] == "http.disconnect" else (False, ordinary_receive)
            if asset_scope is None:
                return False, ordinary_receive
            # The ordinary RAM reserve is not a requirement to read at most two
            # small installed assets. Don't retain new cache bodies inside it.
            if self.resource_sample and self.resource_sample["memory_headroom_bytes"] < 2 * MAX_CACHED_ASSET_BYTES:
                asset_scope = {**asset_scope, SKIP_ASSET_CACHE: True}
            await self.application(asset_scope, asset_receive, send)
            return True, None
        finally:
            # A cancelled ASGI task cannot stop a finder already in a syscall.
            if qualification is not None and not qualification.done():
                qualification.add_done_callback(self._release_cold_static_slot)
            else:
                self._release_cold_static_slot()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    def _ordinary_full(self):
        if self.max_active is None:
            return False
        return self.active >= self.max_active or self.active - self.save_active >= max(1, self.max_active - 1)

    async def _serve_ordinary(self, scope, receive, send, buffered):
        scope = {**scope, DEFER_BUFFERED_RESPONSE: buffered.defer}
        route_root = scope["path"].removeprefix("/").partition("/")[0]
        if scope["method"] not in {"GET", "HEAD"} or route_root in {"add", "admin", "api"}:
            return await self.application(scope, receive, buffered.wrap(send))

        loop = asyncio.get_running_loop()
        admitted_at = loop.time()
        deadline = admitted_at + _REPLAY_PREHEADER_TIMEOUT_SECONDS
        timer = storage_timer = None
        timeout_response = timeout_span = None
        timeout_at = None
        headers_started = finished = client_disconnected = False
        replay_classified_at = arm_scheduled_at = armed_at = None
        replay_built = False
        current_operation = [None]

        def classify_replay():
            classified_at = loop.time()
            span = active_replay_http_span()
            loop.call_soon_threadsafe(arm, span, classified_at, loop.time())

        def mark_replay_built():
            nonlocal replay_built
            replay_built = True

        def operation_site(operation, *, include_parent_groups=False):
            output_path = operation.phase in ("output_path_open", "output_root_lookup")
            callsite, groups = replay_io_sample(operation.thread_id, include_parent_groups=output_path and include_parent_groups)
            process_id = operation.process_id
            syscall = replay_io_syscall(operation.native_thread_id, process_id=process_id)
            kernel_wait = replay_io_kernel_wait(operation.native_thread_id, process_id=process_id)
            if process_id is not None:
                callsite += f" lookup_pid={process_id}"
            if groups:
                callsite += f" parents={','.join(groups)}"
            if syscall is not None:
                number, arch = syscall
                callsite += f" syscall={number} arch={arch}"
            if kernel_wait:
                callsite += f" kernel_wait={kernel_wait}"
            if operation.phase == "output_path_open" and (stage := operation.lookup_stage()):
                callsite += f" lookup_stage={stage}"
            return callsite

        async def send_timeout(operation, observed_at, callsite, stage, timing):
            body = b"Archive replay timed out before the response started.\n"
            headers = [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ]
            if scope.get("http_version", "1.1").startswith("1."):
                headers.append((b"connection", b"close"))
            try:
                await send({"type": "http.response.start", "status": 504, "headers": headers})
                await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
            except OSError:
                # ASGI may report a closed client connection if it disconnects
                # just as the storage deadline fires.
                pass
            if operation is not None:
                logging.getLogger("uvicorn.error").info(
                    "Replay preheader timeout during %s after %.1f ms in operation at %s wait=%s %s",
                    operation.phase,
                    (observed_at - operation.started_at) * 1000,
                    callsite,
                    operation.wait_id,
                    timing,
                )
            else:
                logging.getLogger("uvicorn.error").info(
                    "Replay preheader timeout outside a measured operation: stage=%s %s",
                    stage,
                    timing,
                )

        def expire():
            nonlocal timeout_response, timeout_at
            # Stop only the process that owns this lookup. Django keeps its
            # admission slot until the process is reaped and the view unwinds.
            # Capture callback entry before callsite sampling and cancellation.
            timeout_at = time.perf_counter()
            callback_at = loop.time()
            operation = current_operation[0]
            if operation is not None:
                # The prior slow-call log may have been rate limited. Keep the
                # eventual return matchable even after the client has gone.
                operation.reported = True
            callsite = operation_site(operation) if operation is not None else None
            if current_operation[0] is not operation:
                callsite = "operation-finished"
            elif operation is not None:
                operation.cancel()
            stage = None
            if operation is None:
                # Record the inner response boundary before discard erases the
                # pending headers and before scheduling a separate send task.
                stage = "buffered_headers" if buffered.headers_buffered else "built_no_headers" if replay_built else "replay_preheaders"
            buffered.discard()
            assert replay_classified_at is not None and arm_scheduled_at is not None and armed_at is not None
            # All offsets use the same monotonic clock as call_at(), never the log time.
            timing = (
                f"admission_to_replay_ms={(replay_classified_at - admitted_at) * 1000:.1f}"
                f" callback_late_ms={max(0.0, (callback_at - deadline) * 1000):.1f}"
                f" pid={os.getpid()} admit_to_schedule_ms={(arm_scheduled_at - admitted_at) * 1000:.1f}"
                f" admit_to_arm_ms={(armed_at - admitted_at) * 1000:.1f}"
            )
            timeout_response = loop.create_task(send_timeout(operation, timeout_at, callsite, stage, timing))
            record_replay_preheader_timeout(timeout_span, operation, timeout_at, loop.time() - admitted_at)

        def report_storage_wait():
            nonlocal storage_timer
            storage_timer = None
            if headers_started or finished or timeout_at is not None:
                return
            operation = current_operation[0]
            now = time.perf_counter()
            if operation is not None and now - operation.started_at >= _SLOW_STORAGE_WAIT_SECONDS:
                if now - self.last_storage_wait_log >= _STORAGE_WAIT_LOG_INTERVAL_SECONDS:
                    callsite = operation_site(operation, include_parent_groups=True)
                    if current_operation[0] is operation:
                        # Sample before the deadline so the kernel wait can be
                        # matched while it still exists, not after a 504 leaves.
                        operation.reported = True
                        self.last_storage_wait_log = now
                        log_format = (
                            "Replay storage wait pending: wait=%s pid=%d tid=%d phase=%s elapsed_ms=%.1f at %s"
                            if operation.storage
                            else "Replay preheader work pending: wait=%s pid=%d tid=%d phase=%s elapsed_ms=%.1f at %s"
                        )
                        logging.getLogger("uvicorn.error").info(
                            log_format,
                            operation.wait_id,
                            os.getpid(),
                            operation.native_thread_id,
                            operation.phase,
                            (now - operation.started_at) * 1000,
                            callsite,
                        )
                        return
            if loop.time() + _SLOW_STORAGE_WAIT_SECONDS < deadline:
                storage_timer = loop.call_later(_SLOW_STORAGE_WAIT_SECONDS, report_storage_wait)

        def arm(span, classified_at, scheduled_at):
            nonlocal timer, storage_timer, timeout_span, replay_classified_at, arm_scheduled_at, armed_at
            if not headers_started and not finished and not client_disconnected and timer is None:
                timeout_span = span
                replay_classified_at, arm_scheduled_at, armed_at = classified_at, scheduled_at, loop.time()
                timer = loop.call_at(deadline, expire)
                if logging.getLogger("uvicorn.error").isEnabledFor(logging.INFO):
                    storage_timer = loop.call_later(_SLOW_STORAGE_WAIT_SECONDS, report_storage_wait)

        async def receive_for_replay():
            nonlocal client_disconnected
            message = await receive()
            if message["type"] == "http.disconnect" and not headers_started and timeout_at is None:
                client_disconnected = True
                # Django waits for its synchronous view when its disconnect
                # listener cancels it. Stop the owned lookup before forwarding.
                operation = current_operation[0]
                if operation is not None:
                    operation.cancel()
            return message

        async def send_before_timeout(message):
            nonlocal headers_started
            if timeout_response is not None:
                return
            if message["type"] == "http.response.start":
                headers_started = True
                if timer is not None:
                    timer.cancel()
                if storage_timer is not None:
                    storage_timer.cancel()
            await send(message)

        try:
            return await self.application(
                {
                    **scope,
                    # The resolved replay is inside the HTTP span, unlike admission.
                    REPLAY_PREHEADER_DEADLINE: classify_replay,
                    REPLAY_PREHEADER_BUILT: mark_replay_built,
                    REPLAY_PREHEADER_TIMEOUT_AT: lambda: timeout_at,
                    REPLAY_PREHEADER_CANCELLED: lambda: timeout_at is not None or client_disconnected,
                    REPLAY_PREHEADER_OPERATION: current_operation,
                    REPLAY_OPEN_FILES: self._replay_open_workers.open,
                    REPLAY_CASEFOLD_PATH: self._replay_open_workers.casefold,
                    REPLAY_SCAN_DIRECTORY: self._replay_open_workers.scan_directory,
                    REPLAY_SELECT_OUTPUT_ROOT: self._replay_open_workers.select_root,
                },
                receive_for_replay,
                buffered.wrap(send_before_timeout),
            )
        finally:
            finished = True
            if timer is not None:
                timer.cancel()
            if storage_timer is not None:
                storage_timer.cancel()
            if timeout_response is not None:
                await cast(asyncio.Task, timeout_response)

    def _observe_admin_headers(self, buffered, send):
        async def observe(message):
            inner_at = buffered.admin_inner_headers_at
            if message["type"] != "http.response.start" or inner_at is None:
                return await send(message)
            outer_at = time.monotonic()
            await send(message)
            before_headers = outer_at - buffered.admin_started_at
            if (
                before_headers >= _SLOW_ADMIN_HEADERS_SECONDS
                and outer_at - self.last_admin_headers_log >= _ADMIN_HEADERS_LOG_INTERVAL_SECONDS
            ):
                self.last_admin_headers_log = outer_at
                logging.getLogger("uvicorn.error").info(
                    "Slow HTTP headers family=admin ingress_to_inner_ms=%.1f inner_to_outer_ms=%.1f buffered=%s",
                    (inner_at - buffered.admin_started_at) * 1000,
                    (outer_at - inner_at) * 1000,
                    buffered.headers_buffered,
                )

        return observe

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.application(scope, receive, send)
        admin_started_at = time.monotonic() if scope["method"] in {"GET", "HEAD"} and scope["path"].startswith("/admin/") else None
        bucket = self._request_bucket()
        # Liveness is answered without opening a request body or consulting
        # collection state, so an active replay must not make the probe fail.
        if is_liveness_request(scope):
            return await self.application(scope, receive, send)
        # A completed, bounded public asset needs no request thread or storage
        # work. Slow archive reads must not prevent the UI loading its CSS/JS.
        if await self.application.send_cached(scope, send):
            return
        # Handle bounded installed assets before they can take the last
        # ordinary slot from a page or its useful action on a cold worker.
        if self.max_active is not None and self.waiting_static < 6 and self._cold_static_io_available():
            if asset := self.application.cold_asset_path(scope):
                handled, receive = await self._serve_installed_asset(scope, asset, receive, send)
                if handled:
                    return

        # Leave one slot for saving without relaxing the ordinary HTTP limit.
        # At the one-slot floor both classes still need to make progress.
        if not self._ordinary_full():
            # A completed card can trigger its viewer and file requests before
            # Django releases the card's slot. At capacity, publish the bounded
            # response or final chunk after cleanup, regardless of worker size.
            buffered = _BufferedResponse(self._ordinary_full, admin_started_at=admin_started_at)
            if admin_started_at is not None:
                send = self._observe_admin_headers(buffered, send)
            self.active += 1
            try:
                result = await self._serve_ordinary(scope, receive, send, buffered)
            finally:
                self.active -= 1
            await buffered.flush(send)
            return result

        route = (scope["method"], scope["path"])
        assert self.max_active is not None
        reason = "HTTP request limit reached: all request slots are occupied."
        if self.active < self.max_active:
            reason = "HTTP request limit reached: ordinary slots are occupied; the remaining slot is reserved for authenticated saves."
        api = route in _SAVE_API_ROUTES
        browser_save = route == ("POST", "/add/")
        if (api or browser_save) and not self.save_active and self.active < max(2, self.max_active) and _offers_credential(scope, api):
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
        body, content_type = self._rejection_body(scope, reason)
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
