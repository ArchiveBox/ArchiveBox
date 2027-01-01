"""Qualify installed static assets without moving their snapshot authorization."""

import os
import stat
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from django.core.exceptions import DisallowedHost
from django.core.handlers.asgi import ASGIRequest
from django.db import connections
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.http.request import MediaType

from archivebox.plugins.discovery import get_installed_static_asset_provider

INSTALLED_STATIC_ASSET = "archivebox.installed_static_asset"
REQUEST_CONFIG_MACHINE = "archivebox.request_config_machine"


def _route(path, query):
    if not path.endswith(".js"):
        return None
    provider = get_installed_static_asset_provider()
    if provider is not None and (path.removeprefix("/"), query) in provider.INSTALLED_STATIC_ASSET_ROUTES:
        return provider
    return None


def represents_installed_static_asset(request):
    return bool(_route(request.path, request.META.get("QUERY_STRING", "").encode("latin-1")))


def candidate_static_asset(scope):
    if scope["path"].encode() != scope.get("raw_path"):
        return False
    encoding = dict(scope.get("headers", ())).get(b"accept-encoding", b"").decode("latin-1")
    return bool(
        any(value.main_type == "gzip" and value.quality > 0 for value in map(MediaType, encoding.split(",")))
        and _route(scope["path"], scope.get("query_string", b"")),
    )


@dataclass(frozen=True)
class InstalledStaticAsset:
    name: str
    source: Path
    stat_result: os.stat_result
    headers: dict[str, str]

    def metadata_response(self):
        return HttpResponse(headers={**self.headers, "Content-Length": str(self.stat_result.st_size)})

    def stream_response(self, response):
        from abx_plugins.plugins.base.django import RangedFileReader, _stream_ranged_file_async

        try:
            file = open(self.source, "rb", opener=_open_no_follow)
        except OSError as exc:
            raise Http404 from exc
        try:
            # Never serve an archive path, replacement or oversized file if
            # the installed source changes between qualification and serving.
            if _file_identity(os.fstat(file.fileno())) != _file_identity(self.stat_result):
                raise Http404
            reader = RangedFileReader(file, stop=self.stat_result.st_size)
            streamed = StreamingHttpResponse(_stream_ranged_file_async(reader), headers=response.headers)
            getattr(streamed, "_resource_closers").append(reader.close)
        except BaseException:
            file.close()
            raise
        return streamed


def _file_identity(info):
    # Readers can update atime while another request has the same file open.
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _open_no_follow(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def qualify_installed_asset(scope, limit):
    from archivebox.config.common import get_request_config
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.crawlers import CRAWLER_USER_AGENT
    from archivebox.core.routes_util import get_listen_subdomain, get_snapshot_host, host_matches, is_snapshot_subdomain

    provider = _route(scope["path"], scope.get("query_string", b""))
    if provider is None:
        return None
    request = ASGIRequest(scope, BytesIO())
    if CRAWLER_USER_AGENT.search(request.headers.get("User-Agent", "")):
        return None
    try:
        # Apply the same committed host/config inputs to the authorized
        # Django request. The served bytes cannot switch to archive storage.
        config = get_request_config(request, resolve_plugins=True)
        host = request.get_host()
        subdomain = get_listen_subdomain(host, config=config)
        if not (
            config.USES_SUBDOMAIN_ROUTING
            and is_snapshot_subdomain(subdomain)
            and host_matches(host, get_snapshot_host(subdomain, config=config))
        ):
            return None
        path = request.path.removeprefix("/")
        result = provider.installed_static_asset(config, path)
        if result is None:
            return None
        source, headers = result
        library_cache = Path(config.ABXPKG_LIB_DIR) / "cache"
        if (
            not source.is_relative_to(library_cache)
            or source.is_relative_to(CONSTANTS.ARCHIVE_DIR)
            or source.resolve(strict=True) != source
            or headers.get("Content-Encoding") != "gzip"
        ):
            return None
        info = source.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
            return None
        return {
            **scope,
            REQUEST_CONFIG_MACHINE: request.__dict__["_archivebox_config_machine"],
            INSTALLED_STATIC_ASSET: InstalledStaticAsset(path, source, info, headers),
        }
    except (DisallowedHost, OSError):
        return None
    finally:
        connections.close_all()
