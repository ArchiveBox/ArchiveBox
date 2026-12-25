from collections import OrderedDict
import mimetypes
from pathlib import Path
from sysconfig import get_path
import stat

from asgiref.sync import sync_to_async

from django.conf import global_settings, settings
from django.contrib import admin
from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import StaticFilesStorage
from django.http import Http404, HttpResponse
from django.urls import Resolver404, resolve
from django.utils.cache import get_conditional_response, set_response_etag
from django.views.decorators.http import require_safe
from django.views.i18n import JavaScriptCatalog

from archivebox.config.constants import CONSTANTS
from archivebox.core.context_processors import get_static_cache_key
from archivebox.core.static_asset_build import PACKAGE_DIR


MAX_CACHED_ASSET_BYTES = 512 * 1024
STATIC_CACHE_BYTES = 16 * 1024 * 1024
_BUILTIN_STATIC_ROOT = PACKAGE_DIR / "templates" / "static"
_UI_ASSET_MIMES = {
    "text/css",
    "text/javascript",
    "application/javascript",
    "image/svg+xml",
    "image/png",
    "image/vnd.microsoft.icon",
    "font/woff2",
}
_INSTALLED_PACKAGE_ROOT = Path(get_path("purelib")).resolve()
# uv run --with can install the entry point separately from Django. Only
# include the admin static directory of the imported Django distribution.
_ADMIN_STATIC_ROOT = Path(admin.__file__).resolve().parent / "static"
_VALIDATED_STATIC_SOURCE = "archivebox.static_asset_source"
SKIP_ASSET_CACHE = "archivebox.skip_static_asset_cache"


def _uses_staticfiles_sources(directories: list[str]) -> bool:
    return list(settings.STATICFILES_DIRS) == directories and list(settings.STATICFILES_FINDERS) == global_settings.STATICFILES_FINDERS


def uses_default_staticfiles_sources() -> bool:
    return _uses_staticfiles_sources(list(settings.BUILTIN_STATICFILES_DIRS))


def _small_installed_file(source):
    if (
        not source.is_relative_to(_BUILTIN_STATIC_ROOT)
        and not source.is_relative_to(_INSTALLED_PACKAGE_ROOT)
        and not source.is_relative_to(_ADMIN_STATIC_ROOT)
    ):
        return False
    info = source.stat(follow_symlinks=False)
    return stat.S_ISREG(info.st_mode) and info.st_size <= MAX_CACHED_ASSET_BYTES and source.resolve(strict=True) == source


class StaticAssetCache:
    """Keep completed immutable UI assets off the database and replay queue."""

    def __init__(self, application):
        self.application = application
        self.responses = OrderedDict()
        self.size = 0

    @staticmethod
    def _cacheable_request(scope):
        if scope["type"] != "http" or scope["method"] not in {"GET", "HEAD"} or scope.get("query_string"):
            return False
        headers = scope.get("headers", ())
        return not any(
            name
            in {b"range", b"if-range", b"if-match", b"if-none-match", b"if-modified-since", b"if-unmodified-since", b"transfer-encoding"}
            or (name == b"content-length" and value != b"0")
            for name, value in headers
        )

    @staticmethod
    def key(scope):
        if not StaticAssetCache._cacheable_request(scope) or not scope["path"].startswith("/static/v/"):
            return None
        # An earlier response cannot prove that a mutable finder still
        # resolves this path to the same file.
        if settings.DEBUG or not uses_default_staticfiles_sources():
            return None
        headers = dict(scope.get("headers", ()))
        # Host and proxy protocol preserve routing/security headers. The only
        # accepted Vary dimensions are included verbatim. Cookie/auth state is
        # deliberately not reused unless Django declares this response public.
        return (
            scope.get("scheme"),
            scope.get("root_path", ""),
            scope["path"],
            *(headers.get(name, b"") for name in (b"host", b"x-forwarded-host", b"x-forwarded-proto", b"accept-encoding", b"user-agent")),
        )

    @staticmethod
    def cold_asset_path(scope):
        # Conditional and range requests, uploads, and custom URL mounts must
        # keep ordinary admission. Do not do filesystem work for those paths.
        path = scope["path"]
        if scope.get("root_path"):
            return None
        # A plugin may opt in one exact encoding/query. Preserve the request's
        # validators for Django, but use the same bodyless admission probe.
        if path.endswith(".js"):
            from archivebox.core.installed_replay_assets import candidate_replay_asset

            if candidate_replay_asset(scope):
                probe = {
                    **scope,
                    "query_string": b"",
                    "headers": [header for header in scope.get("headers", ()) if header[0] != b"if-none-match"],
                }
                if StaticAssetCache._cacheable_request(probe):
                    return "installed-replay", None
        if not StaticAssetCache._cacheable_request(scope):
            return None
        if path.startswith("/static/plugin-icons/") and path.endswith(".svg"):
            return None, None
        if not path.startswith("/static/v/"):
            return None
        version, _, name = path.removeprefix("/static/v/").partition("/")
        if any(part in {"", ".", ".."} for part in name.split("/")):
            return None
        if name.endswith((".css", ".js", ".mjs", ".svg", ".png", ".ico", ".woff2")):
            return version, name
        return None

    @staticmethod
    @sync_to_async(thread_sensitive=False)
    def installed_asset_scope(scope, version, name):
        if version == "installed-replay" and name is None:
            from archivebox.core.installed_replay_assets import qualify_replay_asset

            return qualify_replay_asset(scope, MAX_CACHED_ASSET_BYTES)
        from archivebox.misc.serve_static import serve_static
        from archivebox.plugins.discovery import get_plugin_catalog, get_plugin_icon_asset, get_replay_document_hooks

        if settings.DEBUG:
            return None
        custom_root = CONSTANTS.CUSTOM_TEMPLATES_DIR / "static" if settings.CUSTOM_TEMPLATES_ENABLED else None
        if custom_root is None:
            if not uses_default_staticfiles_sources():
                return None
        elif version is None or not _uses_staticfiles_sources([str(custom_root), *settings.BUILTIN_STATICFILES_DIRS]):
            return None
        try:
            match = resolve(scope["path"])
            if version is None:
                if match.func is not plugin_icon:
                    return None
                plugin, fingerprint = match.kwargs["plugin"], match.kwargs["fingerprint"]
                source = get_plugin_catalog().template_path(plugin, "icon") if plugin in get_plugin_catalog() else None
                if source is None or not _small_installed_file(source):
                    return None
                asset = get_plugin_icon_asset(plugin)
                return scope if asset is not None and asset[0] == fingerprint and len(asset[1]) <= MAX_CACHED_ASSET_BYTES else None
            if version != get_static_cache_key():
                return None
            content_type, _ = mimetypes.guess_type(name)
            if content_type not in _UI_ASSET_MIMES:
                return None
            if match.func is admin_js_catalog:
                # The stock catalog is part of the installed asset fingerprint.
                # Localized or other dynamic media keep ordinary admission.
                if custom_root is None and not (settings.USE_I18N or settings.LOCALE_PATHS or settings.FORMAT_MODULE_PATH):
                    return scope
                return None
            if match.func is not serve_static or match.kwargs != {"version": version, "path": name}:
                return None
            # A collection can add an override while this worker is running.
            # Use the ordinary finder's precedence for each request.
            selected = finders.find(name)
            if not selected:
                return None
            source = Path(selected)
            if custom_root is not None and source.is_relative_to(custom_root):
                return None
            if _small_installed_file(source) and not get_replay_document_hooks(source.name, content_type):
                # Django still pins and serves the file through its ordinary
                # view; no need to perform the same finder lookup again.
                return {**scope, _VALIDATED_STATIC_SOURCE: (name, selected)}
        except (OSError, Resolver404):
            pass
        return None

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
        if key is None or scope["method"] != "GET" or scope.get(SKIP_ASSET_CACHE):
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
                if size > MAX_CACHED_ASSET_BYTES:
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
                        while len(self.responses) > 128 or self.size > STATIC_CACHE_BYTES:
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
    assert isinstance(response, HttpResponse)
    immutable = version == get_static_cache_key() and not request.GET and not settings.DEBUG
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "public, no-cache"
    set_response_etag(response)
    # Django returns the supplied catalog when no conditional header matches.
    conditional = get_conditional_response(request, etag=response.headers["ETag"], response=response)
    assert conditional is not None
    return conditional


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
