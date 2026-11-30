"""Keep replay bursts from exhausting the shared web worker."""

import io
import logging
import os
import random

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
        SessionMiddleware(lambda request: None).process_request(request)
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
        if max_active is None:
            from archivebox.workers.resource_admission import resource_admission

            workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
            max_active = resource_admission.http_limit(workers, self.active)
            logging.getLogger("uvicorn.error").info("HTTP request limit: total=%d workers=%d", max_active, workers)
        self.max_active = max_active

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.application(scope, receive, send)
        # A completed, bounded public asset needs no request thread or storage
        # work. Slow archive reads must not prevent the UI loading its CSS/JS.
        if await self.application.send_cached(scope, send):
            return
        # Leave one slot for saving without relaxing the ordinary HTTP limit.
        # At the one-slot floor both classes still need to make progress.
        ordinary_limit = max(1, self.max_active - 1)
        if self.active - self.save_active < ordinary_limit and self.active < self.max_active:
            self.active += 1
            try:
                return await self.application(scope, receive, send)
            finally:
                self.active -= 1

        route = (scope["method"], scope["path"])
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

        body = b"Server is under high load. Please try again shortly.\n"
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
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
