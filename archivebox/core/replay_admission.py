"""Keep replay bursts from exhausting the shared web worker."""

import io
import json
import logging
import os
import random
import time
from collections import deque
from html import escape

from asgiref.sync import sync_to_async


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


class ReplayAdmission:
    """Reject excess HTTP work before Django creates a request thread.

    Keep the slot through body delivery and cleanup: reads can stay blocked on
    archive storage even after headers have gone out or the client disconnects.
    Each Uvicorn worker runs on one event loop, so check and reserve before any
    await. Reserve one slot for authenticated submissions and their native Persona lookup.
    """

    def __init__(self, application, max_active=None):
        from archivebox.core.staticfiles import StaticAssetCache

        self.application = StaticAssetCache(application)
        self.active = 0
        self.save_active = False
        self.resource_sample = None
        self.started_at = time.monotonic()
        # One bucket per second bounds accounting at 60 entries even during
        # overload. Count arrivals (including cached assets) and gate rejections,
        # never response completions, so slow bodies cannot skew the denominator.
        self.recent = deque(maxlen=60)
        if max_active is None:
            from archivebox.workers.resource_admission import resource_admission

            workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
            max_active = resource_admission.http_limit(workers, self.active)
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
        from archivebox.workers.request_activity import request_activity

        now = time.monotonic()
        assert self.max_active is not None
        families, stages = {}, {}
        for key, count in request_activity().items():
            if count:
                family, stage = key.split(".")
                families[family] = families.get(family, 0) + count
                stages[stage] = stages.get(stage, 0) + count
        received = sum(bucket[1] for bucket in self.recent)
        rejected = sum(bucket[2] for bucket in self.recent)
        resources = None
        if self.resource_sample is not None:
            resources = dict(self.resource_sample)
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
        if rejected == 1:
            logging.getLogger("uvicorn.error").info(
                "HTTP request rejected: pid=%d limit=%d active=%d save_active=%s "
                "active_requests=%s request_stages=%s resources=%s",
                os.getpid(),
                self.max_active,
                self.active,
                self.save_active,
                families,
                stages,
                resources,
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

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.application(scope, receive, send)
        bucket = self._request_bucket()
        # A completed, bounded public asset needs no request thread or storage
        # work. Slow archive reads must not prevent the UI loading its CSS/JS.
        if await self.application.send_cached(scope, send):
            return
        # Leave one slot for saving without relaxing the ordinary HTTP limit.
        # At the one-slot floor both classes still need to make progress.
        ordinary_limit = max(1, self.max_active - 1) if self.max_active is not None else None
        if ordinary_limit is None or (self.active - self.save_active < ordinary_limit and self.active < self.max_active):
            self.active += 1
            try:
                return await self.application(scope, receive, send)
            finally:
                self.active -= 1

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
