"""
ASGI config for archivebox project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/stable/howto/deployment/asgi/
"""

from io import BytesIO

from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from django.core.handlers.exception import convert_exception_to_response
from django.middleware.security import SecurityMiddleware
from django.conf import settings

from archivebox.config.django import setup_django
from archivebox.core.card_cache import CardCache, capture_card
from archivebox.core.health import HealthCheckView, is_liveness_request
from archivebox.core.installed_replay_assets import REQUEST_CONFIG_MACHINE
from archivebox.core.replay_admission import DEFER_BUFFERED_RESPONSE, MAX_DEFERRED_RESPONSE_BYTES, ReplayAdmission
from archivebox.core.replay_timing import ReplayPhaseObserver
from archivebox.workers.request_activity import RequestActivityObserver, bind_request_activity
from archivebox.plugins.discovery import wrap_plugin_asgi

setup_django(check_db=True)


class ArchiveBoxASGIHandler(ASGIHandler):
    async def handle(self, scope, receive, send):
        close = None

        def own(closer):
            nonlocal close
            if close is not None:
                raise RuntimeError("An upstream already owns this request's response stream")
            close = closer

        # Optional private capability for a host plugin streaming an upstream
        # response. Django may drop a view response before (or during) send;
        # the outer HTTP lifetime is the only reliable final cleanup owner.
        try:
            await super().handle({**scope, "archivebox.own_response_stream": own}, receive, send)
        finally:
            if close is not None:
                await close()

    async def run_get_response(self, request):
        response = await super().run_get_response(request)
        capture_card(request, response)
        defer = request.scope.get(DEFER_BUFFERED_RESPONSE)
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
                defer(stream_end=len(response.content) > min(self.chunk_size, MAX_DEFERRED_RESPONSE_BYTES))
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
                request._archivebox_config_machine = scope[REQUEST_CONFIG_MACHINE]
            bind_request_activity(request)
        return request, error


django_handler = ArchiveBoxASGIHandler()
django_application = ReplayPhaseObserver(CardCache(django_handler))
liveness_response = convert_exception_to_response(SecurityMiddleware(HealthCheckView.as_view()))


@RequestActivityObserver
async def application(scope, receive, send):
    if is_liveness_request(scope):
        # Keep transport tracing and the existing security response headers,
        # without waking the collection's request-start and cleanup signals.
        with BytesIO() as body:
            response = liveness_response(ASGIRequest(scope, body))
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


application = ReplayAdmission(wrap_plugin_asgi(application, settings.CONFIG.model_dump(mode="json")))
