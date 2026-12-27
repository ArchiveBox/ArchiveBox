"""
ASGI config for archivebox project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/stable/howto/deployment/asgi/
"""

from django.http import HttpResponse
from collections.abc import Callable, Awaitable
from typing import cast
import os
from copy import deepcopy
from io import BytesIO

from asgiref.sync import sync_to_async
from asgiref.typing import Scope
from django.core import signals
from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler, ASGIRequest, get_script_prefix
from django.core.handlers.base import BaseHandler
from django.core.handlers.exception import convert_exception_to_response
from django.middleware.security import SecurityMiddleware
from django.urls import set_script_prefix
from django.conf import settings

from archivebox.config.django import setup_django
from archivebox.core.card_cache import CardCache, capture_card
from archivebox.core.health import HealthCheckView, is_liveness_request
from archivebox.core.installed_static_assets import REQUEST_CONFIG_MACHINE
from archivebox.core.replay_admission import DEFER_BUFFERED_RESPONSE, MAX_DEFERRED_RESPONSE_BYTES, ReplayAdmission
from archivebox.core.replay_timing import ReplayPhaseObserver
from archivebox.workers.request_activity import RequestActivityObserver, bind_request_activity
from archivebox.plugins.discovery import wrap_plugin_asgi

setup_django(check_db=True)


class ArchiveBoxASGIHandler(ASGIHandler):
    async def send_response(self, response, send):
        # Include health and replay responses so operators can identify the
        # serving node in the browser even when requests use one public host.
        node = os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip()
        if node and node.isascii() and node.isprintable():
            response["X-ArchiveBox-Node"] = node
        await super().send_response(response, send)

    async def __call__(self, scope, receive, send):
        if "archivebox.card_response" not in scope:
            return await super().__call__(scope, receive, send)

        # Card GETs use synchronous middleware and views. Run signals,
        # database work and cleanup on the same reused thread. Starting a
        # new thread per iframe dominates the cost of small cards.
        try:
            body = await self.read_body(receive)
        except RequestAborted:
            return
        response = await self._render_card(scope, body)
        assert response is not None
        try:
            await self.send_response(response, send)
        finally:
            if response.streaming:
                await sync_to_async(response.close)()

    @sync_to_async
    def _render_card(self, scope, body):
        with body:
            set_script_prefix(get_script_prefix(scope))
            signals.request_started.send(sender=type(self), scope=scope)
            request, response = self.create_request(scope, body)
            try:
                if request is not None:
                    batch = scope["archivebox.card_batch"]
                    if "machine" in batch:
                        setattr(request, "_archivebox_config_machine", deepcopy(batch["machine"]))
                    response = card_handler.get_response(request)
                    capture_card(request, response)
                    if scope["archivebox.card_response"] and "machine" not in batch:
                        batch["machine"] = getattr(request, "_archivebox_config_machine")
                return response
            finally:
                if response is not None:
                    setattr(response, "_handler_class", type(self))
                    # A buffered response owns its bytes after close. Finish
                    # cleanup even if the caller disconnects during the render.
                    if not response.streaming:
                        response.close()
                else:
                    signals.request_finished.send(sender=type(self))

    async def handle(self, scope: Scope, receive, send):
        close: Callable[[], Awaitable[None]] | None = None

        def own(closer):
            nonlocal close
            if close is not None:
                raise RuntimeError("An upstream already owns this request's response stream")
            close = closer

        # Optional private capability for a host plugin streaming an upstream
        # response. Django may drop a view response before (or during) send;
        # the outer HTTP lifetime is the only reliable final cleanup owner.
        try:
            # ASGI permits middleware-specific keys in addition to the standard scope.
            request_scope = cast(Scope, {**scope, "archivebox.own_response_stream": own})
            await super().handle(request_scope, receive, send)
        finally:
            if closer := cast(Callable[[], Awaitable[None]] | None, close):
                await closer()

    async def run_get_response(self, request):
        response = await super().run_get_response(request)
        defer = getattr(request, "scope").get(DEFER_BUFFERED_RESPONSE)
        if defer is not None:
            if response.streaming:
                if getattr(response, "_archivebox_defer_stream_end", False):
                    defer(stream_end=True)
                else:
                    status = response.status_code
                    full_file = status == 200 and getattr(response, "_archivebox_fixed_length_file_stream", False)
                    if full_file or (status == 206 and response.has_header("Content-Range")):
                        try:
                            size = int(response.get("Content-Length", "0"))
                        except ValueError:
                            size = 0
                        if size > 0 and (full_file or size <= MAX_DEFERRED_RESPONSE_BYTES):
                            defer(stream_end=True, content_length=size, status=status)
            else:
                defer(stream_end=len(cast(HttpResponse, response).content) > min(self.chunk_size, MAX_DEFERRED_RESPONSE_BYTES))
        return response

    def create_request(self, scope, body_file):
        # ASGI already spools the complete body. Django's multipart parser
        # otherwise treats chunked uploads without Content-Length as empty.
        if not any(name == b"content-length" for name, _value in scope.get("headers", [])):
            body_file.seek(0, 2)
            length = body_file.tell()
            body_file.seek(0)
            scope = {**scope, "headers": [*scope.get("headers", []), (b"content-length", str(length).encode("ascii"))]}
        request, error = super().create_request(scope, body_file)
        if request is not None:
            if REQUEST_CONFIG_MACHINE in scope:
                setattr(request, "_archivebox_config_machine", scope[REQUEST_CONFIG_MACHINE])
            bind_request_activity(request)
            return request, None
        assert error is not None
        return None, error


card_handler = BaseHandler()
card_handler.load_middleware()
django_handler = ArchiveBoxASGIHandler()
django_application = ReplayPhaseObserver(CardCache(django_handler))
liveness_response = convert_exception_to_response(SecurityMiddleware(HealthCheckView.as_view()))


@RequestActivityObserver
async def django_request(scope, receive, send):
    if is_liveness_request(scope):
        # Keep transport tracing and the existing security response headers,
        # without waking the collection's request-start and cleanup signals.
        with BytesIO() as body:
            response = cast(HttpResponse, liveness_response(ASGIRequest(scope, body)))
            if scope["method"] == "HEAD":
                response.content = b""
            return await django_handler.send_response(response, send)
    if scope["type"] == "websocket":
        from django.urls import Resolver404, resolve
        from archivebox.plugins.discovery import get_plugin_apps
        from archivebox.plugins.host import host

        try:
            name = resolve(scope["path"]).view_name
        except Resolver404:
            name = None
        for app in get_plugin_apps().values():
            views = getattr(app, "get_websocket_views", None)
            view = views(host).get(name) if views is not None else None
            if view is not None:
                return await view(scope, receive, send)
        await send({"type": "websocket.close", "code": 1008})
        return
    return await django_application(scope, receive, send)


application = ReplayAdmission(wrap_plugin_asgi(django_request, settings.CONFIG.model_dump(mode="json")))
