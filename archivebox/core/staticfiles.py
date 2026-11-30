from collections import OrderedDict

from django.conf import settings
from django.contrib.staticfiles.storage import StaticFilesStorage
from django.http import Http404, HttpResponse
from django.utils.cache import get_conditional_response, set_response_etag
from django.views.decorators.http import require_safe
from django.views.i18n import JavaScriptCatalog

from archivebox.core.context_processors import get_static_cache_key


class StaticAssetCache:
    """Keep completed immutable UI assets off the database and replay queue."""

    def __init__(self, application):
        self.application = application
        self.responses = OrderedDict()
        self.size = 0

    @staticmethod
    def key(scope):
        if scope["type"] != "http" or scope["method"] not in {"GET", "HEAD"} or scope.get("query_string"):
            return None
        if not scope["path"].startswith("/static/v/"):
            return None
        headers = dict(scope.get("headers", ()))
        if any(
            name in headers for name in (b"range", b"if-range", b"if-match", b"if-none-match", b"if-modified-since", b"if-unmodified-since")
        ):
            return None
        if headers.get(b"content-length", b"0") != b"0" or b"transfer-encoding" in headers:
            return None
        # Host and proxy protocol preserve routing/security headers. The only
        # accepted Vary dimensions are included verbatim. Cookie/auth state is
        # deliberately not reused unless Django declares this response public.
        return (
            scope.get("scheme"),
            scope.get("root_path", ""),
            scope["path"],
            *(headers.get(name, b"") for name in (b"host", b"x-forwarded-host", b"x-forwarded-proto", b"accept-encoding", b"user-agent")),
        )

    async def send_cached(self, scope, send):
        key = self.key(scope)
        if key is None or key not in self.responses:
            return False
        headers, body = self.responses[key]
        self.responses.move_to_end(key)
        await send({"type": "http.response.start", "status": 200, "headers": list(headers)})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})
        return True

    async def __call__(self, scope, receive, send):
        key = self.key(scope)
        if key is None or scope["method"] != "GET":
            return await self.application(scope, receive, send)
        headers = None
        chunks = []
        size = 0

        async def observe(message):
            nonlocal headers, size
            if message["type"] == "http.response.start" and message["status"] == 200:
                values = {name.lower(): value for name, value in message.get("headers", ())}
                vary = {name.strip().lower() for name in values.get(b"vary", b"").split(b",") if name.strip()}
                if (
                    values.get(b"cache-control") == b"public, max-age=31536000, immutable"
                    and b"set-cookie" not in values
                    and b"etag" in values
                    and vary <= {b"accept-encoding", b"user-agent"}
                ):
                    headers = list(message["headers"])
            elif message["type"] == "http.response.body" and headers is not None:
                body = message.get("body", b"")
                size += len(body)
                # Bound both a single streamed response and the whole worker's
                # cache; archive payloads and large assets never accumulate here.
                if size > 512 * 1024:
                    headers = None
                    chunks.clear()
                else:
                    chunks.append(body)
                    if not message.get("more_body", False):
                        previous = self.responses.pop(key, None)
                        if previous is not None:
                            self.size -= len(previous[1])
                        self.responses[key] = (headers, b"".join(chunks))
                        self.size += size
                        while len(self.responses) > 128 or self.size > 16 * 1024 * 1024:
                            self.size -= len(self.responses.popitem(last=False)[1][1])
            await send(message)

        return await self.application(scope, receive, observe)


class VersionedStaticFilesStorage(StaticFilesStorage):
    def url(self, name):
        url = super().url(name)
        if url.startswith(settings.STATIC_URL):
            # A directory prefix also versions relative CSS imports, fonts,
            # icon sprites, and JavaScript module imports.
            path = url.removeprefix(settings.STATIC_URL)
            return f"{settings.STATIC_URL}v/{get_static_cache_key()}/{path}"
        return url


@require_safe
def admin_js_catalog(request, version):
    # The fixed English catalog only depends on the deployed Django code and
    # formats. Use Django's generator so its JS contract follows the installed version.
    response = JavaScriptCatalog.as_view(packages=["django.contrib.admin"])(request)
    immutable = version == get_static_cache_key() and not request.GET and not settings.DEBUG
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "public, no-cache"
    set_response_etag(response)
    return get_conditional_response(request, etag=response.headers["ETag"], response=response)


@require_safe
def plugin_icon(request, plugin, fingerprint):
    from archivebox.plugins.discovery import get_plugin_icon_asset

    asset = get_plugin_icon_asset(plugin)
    if asset is None or asset[0] != fingerprint:
        raise Http404
    etag = f'"{fingerprint}"'
    response = get_conditional_response(request, etag=etag)
    if response is None:
        response = HttpResponse(asset[1], content_type="image/svg+xml")
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src data:"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
