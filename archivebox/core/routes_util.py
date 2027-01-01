from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, TYPE_CHECKING
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit, urlunsplit

from django.http.request import split_domain_port, validate_host
from django.utils.http import url_has_allowed_host_and_scheme

from archivebox.config.common import get_config, get_request_config

if TYPE_CHECKING:
    from archivebox.config.common import ArchiveBoxBaseConfig
    from archivebox.core.models import Snapshot

_SNAPSHOT_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,36}$")
_SNAPSHOT_SUBDOMAIN_RE = re.compile(r"^snap-(?P<suffix>[0-9a-fA-F]{12})$")
_ROLE_SUBDOMAIN_LABELS = ("admin", "web", "api")
_URL_PATH_SAFE = "/@-._~!$&'()*+,;="
_URL_FRAGMENT_SAFE = "/@-._~!$&'()*+,;="


def build_snapshot_export_urls(filters, *, api=False, request=None) -> dict[str, str]:
    """Export the full snapshot selection using stable, credential-free URLs."""
    from django.apps import apps
    from django.urls import reverse
    from archivebox.core.exports import normalize_export_query, snapshot_admin_sort
    from archivebox.search.config import get_search_mode
    from archivebox.search.query import SNAPSHOT_PROVENANCE_SCOPES

    query = normalize_export_query(filters)
    if query.get("q") and request is not None:
        query["search_mode"] = get_search_mode(query.get("search_mode") or "query", config=get_request_config(request))
    if request is not None and not api and query.get("o"):
        ordering = snapshot_admin_sort(query["o"], request=request)
        query.pop("o")
        if ordering:
            query["sort"] = ",".join([*ordering, "-id"])
    if api:
        query["public_only"] = "1"
        if not query.get("sort"):
            query["sort"] = "-bookmarked_at,-created_at,id"
    elif not query.get("sort") and not query.get("o") and not query.get("folder"):
        query["sort"] = "-created_at,-id"
    route = "api-1:snapshot_export" if api else "admin:core_snapshot_export"
    formats = ("rss", "csv", "jsonl")
    if apps.is_installed("archivebox.domains"):
        formats += ("html_zip", "wacz")
    suffix = "?" + query.urlencode() if query else ""
    # A sidebar may build one set of these URLs per row. Within one
    # request the reversed format paths are fixed; only the suffix varies.
    cached_paths = request.__dict__.setdefault("_snapshot_export_route_paths", {}) if request is not None else {}
    paths = cached_paths.get(route)
    if paths is None:
        paths = {format: reverse(route, args=[format]) for format in formats}
        cached_paths[route] = paths
    urls = {format: paths[format] + suffix for format in formats}
    if api:
        urls = {"rss_public": urls.pop("rss"), **urls}
    # Public feeds reject admin-only provenance filters. Never offer a link
    # that would have to drop the selected scope to return a usable feed.
    elif not any(query.get(scope) for scope in SNAPSHOT_PROVENANCE_SCOPES):
        public_query = query.copy()
        public_query["public_only"] = "1"
        urls = {
            "rss": urls.pop("rss"),
            "rss_public": paths["rss"] + "?" + public_query.urlencode(),
            **urls,
        }
    return urls


def split_host_port(host: str) -> tuple[str, str | None]:
    parsed = urlparse(f"//{host}")
    hostname = (parsed.hostname or host or "").lower()
    port = str(parsed.port) if parsed.port else None
    return hostname, port


def _normalize_base_url(value: str | None) -> str:
    if not value:
        return ""
    base = value.strip()
    if not base:
        return ""
    if "://" not in base:
        base = f"http://{base}"
    parsed = urlparse(base)
    if not parsed.netloc:
        return ""
    # Accept ``*.<host>`` as a synonym for ``<host>`` so users can paste the
    # wildcard-friendly form (e.g. from the banner suggestion) without it
    # leaking ``*.`` into every downstream URL. Subdomain routing already
    # prepends the appropriate role label (admin/web/api/snap-*) at build
    # time, so the bare base host is what we want to store.
    netloc = parsed.netloc
    while netloc.startswith("*."):
        netloc = netloc[2:]
    if not netloc:
        return ""
    return f"{parsed.scheme}://{netloc}"


def normalize_base_url(value: str | None) -> str:
    return _normalize_base_url((value or "").partition(",")[0])


@lru_cache(maxsize=64)
def configured_base_urls(value: str) -> tuple[str, ...]:
    """Preserve operator order so exports always use the first origin."""
    return tuple(dict.fromkeys(url for entry in value.split(",") if (url := normalize_base_url(entry))))


def request_base_url(request, config: ArchiveBoxBaseConfig) -> str:
    """Only explicitly configured origins can carry an admin session."""
    if request is None or not config.BASE_URL:
        return ""
    host, port = split_host_port(request.get_host())
    default = 443 if request.is_secure() else 80
    for url in configured_base_urls(config.BASE_URL):
        base = urlsplit(url)
        if request.scheme != base.scheme or int(port or default) != (base.port or default):
            continue
        if host == base.hostname or (config.USES_SUBDOMAIN_ROUTING and host.endswith(f".{base.hostname}")):
            return url
    return ""


def _csrf_trusted_origins(config) -> list[str]:
    raw = (config.CSRF_TRUSTED_ORIGINS or "").strip()
    if not raw:
        return []
    seen: list[str] = []
    for entry in raw.split(","):
        normalized = _normalize_base_url(entry.strip())
        if normalized and normalized not in seen:
            seen.append(normalized)
    return seen


def derive_base_url_from_csrf(config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    """Pick a single CSRF_TRUSTED_ORIGINS entry to act as the implicit BASE_URL.

    0.7.3 → 0.9.0 upgrade path: any reverse-proxied 0.7.3 deployment already
    had ``CSRF_TRUSTED_ORIGINS=https://archive.example.com`` set (required for
    admin login to work). On upgrade, ``BASE_URL`` is the new knob — but it
    defaults to empty, and falling through to ``BIND_ADDR`` produces an
    unreachable URL like ``http://0.0.0.0:5797``. If the user has exactly one
    CSRF origin we treat it as the implicit BASE_URL so links/redirects keep
    pointing at the public hostname they already configured.

    Returns ``""`` when the inference is ambiguous (multiple origins) or
    impossible (none set) so callers fall through to their next strategy.
    """
    config = config or get_config(**config_kwargs)
    origins = _csrf_trusted_origins(config)
    if len(origins) == 1:
        return origins[0]
    return ""


def get_listen_host(config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or get_config(**config_kwargs)
    return (config.BIND_ADDR or "").strip()


def _with_port(host: str, port: str | None) -> str:
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def strip_role_subdomain(host: str) -> str:
    """Strip leading ``admin.`` / ``web.`` / ``api.`` / ``snap-*.``
    labels from a host (preserving the port). Strips repeatedly so an
    already-compounded host like ``snap-X.snap-X.<base>`` reduces all the
    way down to ``<base>``.

    Used when we want to recover the canonical base host from a request that
    arrived on a role subdomain — otherwise builders that prepend their own
    role label (e.g. ``snap-X.``) compound onto the existing prefix and you
    get ``snap-X.snap-X.snap-X.<base>`` on every click.
    """
    if not host:
        return ""
    hostname, port = split_host_port(host)
    while hostname and "." in hostname:
        head, _sep, rest = hostname.partition(".")
        if head in _ROLE_SUBDOMAIN_LABELS or _SNAPSHOT_SUBDOMAIN_RE.match(head):
            hostname = rest
            continue
        break
    return _with_port(hostname, port)


def _is_local_bind_host(host: str) -> bool:
    return host in {"", "0.0.0.0", "::", "127.0.0.1", "::1", "localhost"}


def canonical_base_host_for_request(request_host: str) -> str:
    """Strip role subdomains and remap loopback hostnames to ``archivebox.localhost``.

    Used by the banner suggestion and the in-browser pin endpoint: when the
    user is hitting the server on raw ``localhost:5797`` or ``127.0.0.1:5797``
    we want to suggest the wildcard-friendly ``archivebox.localhost`` family
    instead, so the eventual pinned ``BASE_URL`` plays nicely with subdomain
    routing without forcing the user to add a /etc/hosts entry.
    """
    hostname, port = split_host_port(strip_role_subdomain(request_host or ""))
    if _is_local_bind_host(hostname):
        hostname = "archivebox.localhost"
    return _with_port(hostname, port)


def _root_host_from_listen(config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or get_config(**config_kwargs)
    listen_host, listen_port = split_host_port(get_listen_host(config=config))
    root_host = "archivebox.localhost" if _is_local_bind_host(listen_host) else listen_host
    return _with_port(root_host, listen_port) if root_host else ""


def get_base_url(request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if origins := configured_base_urls(config.BASE_URL):
        return origins[0]

    # A) Implicit BASE_URL from a single CSRF_TRUSTED_ORIGINS entry. Catches
    # 0.7.3 → 0.9.0 upgrades where users already set CSRF_TRUSTED_ORIGINS
    # for their reverse-proxy login but never set BASE_URL.
    csrf_derived = derive_base_url_from_csrf(config)
    if csrf_derived:
        return csrf_derived

    scheme = request.scheme if request else "http"
    if request:
        req_host, req_port = split_host_port(request.get_host())
        if req_host.endswith(".archivebox.localhost"):
            return f"{scheme}://{_with_port('archivebox.localhost', req_port)}"
        if _is_local_bind_host(req_host) and config.USES_SUBDOMAIN_ROUTING:
            return f"{scheme}://{_with_port('archivebox.localhost', req_port)}"
        # C) Per-request fallback: when ``BASE_URL`` is unset and CSRF didn't
        # give us a single origin, trust the request's Host header — but first
        # peel off any ``admin.`` / ``web.`` / ``api.`` / ``snap-*.`` label.
        # Otherwise the URL builders below prepend their own role label onto a
        # host that already carries one, producing the ``snap-X.snap-X.snap-X``
        # compounding bug. Django has already admitted the host via
        # ALLOWED_HOSTS; the misconfig banner surfaces the case where the
        # resulting URL doesn't match what the operator probably intended.
        canonical_host = strip_role_subdomain(request.get_host())
        return f"{scheme}://{canonical_host}"

    root_host = _root_host_from_listen(config=config)
    return f"{scheme}://{root_host}" if root_host else ""


def get_base_host(request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    base = request_base_url(request, config) or get_base_url(request=request, config=config)
    return urlparse(base).netloc.lower()


def _build_base_host(subdomain: str | None, request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    base_host = get_base_host(request=request, config=config, **config_kwargs)
    if not base_host:
        return ""
    host, port = split_host_port(base_host)
    full_host = f"{subdomain}.{host}" if subdomain else host
    return _with_port(full_host, port)


def get_admin_host(config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_host(request=request, config=config)
    return _build_base_host("admin", request=request, config=config)


def get_web_host(config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_host(request=request, config=config)
    return _build_base_host("web", request=request, config=config)


def get_api_host(config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_host(request=request, config=config)
    return _build_base_host("api", request=request, config=config)


def get_snapshot_subdomain(snapshot_id: str) -> str:
    normalized = re.sub(r"[^0-9a-fA-F]", "", snapshot_id or "")
    suffix = (normalized[-12:] if len(normalized) >= 12 else normalized).lower()
    return f"snap-{suffix}"


def get_snapshot_host(snapshot_id: str, config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_host(request=request, config=config)
    return _build_base_host(get_snapshot_subdomain(snapshot_id), request=request, config=config)


def get_original_host(domain: str, config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_host(request=request, config=config)
    return _build_base_host(domain, request=request, config=config)


def is_snapshot_subdomain(subdomain: str) -> bool:
    value = (subdomain or "").strip()
    return bool(_SNAPSHOT_SUBDOMAIN_RE.match(value) or _SNAPSHOT_ID_RE.match(value))


def get_snapshot_lookup_key(snapshot_ref: str) -> str:
    value = (snapshot_ref or "").strip().lower()
    match = _SNAPSHOT_SUBDOMAIN_RE.match(value)
    if match:
        return match.group("suffix")
    if _SNAPSHOT_ID_RE.match(value):
        return re.sub(r"[^0-9a-fA-F]", "", value).lower()
    return value


def get_listen_subdomain(request_host: str, config: ArchiveBoxBaseConfig | None = None, request=None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return ""
    req_host, req_port = split_host_port(request_host)
    base_host, base_port = split_host_port(get_base_host(request=request, config=config))
    if not base_host:
        return ""
    if base_port and req_port and base_port != req_port:
        return ""
    if req_host == base_host:
        return ""
    suffix = f".{base_host}"
    if req_host.endswith(suffix):
        return req_host[: -len(suffix)]
    return ""


def host_matches(request_host: str, target_host: str) -> bool:
    if not request_host or not target_host:
        return False
    req_host, req_port = split_host_port(request_host)
    target_host_only, target_port = split_host_port(target_host)
    if req_host != target_host_only:
        return False
    return not (target_port and req_port and target_port != req_port)


def get_public_host_patterns(config: ArchiveBoxBaseConfig) -> list[str]:
    """Public UI hosts explicitly configured by the operator, plus BASE_URL."""
    hosts = [host.strip().lower() for host in config.ALLOWED_HOSTS.split(",") if host.strip()]
    # Do not derive admission from request Host: that would bless every caller.
    # The implicit CSRF base keeps older single-domain collections working.
    origins = configured_base_urls(config.BASE_URL) or _csrf_trusted_origins(config)
    if config.BASE_URL or len(origins) == 1:
        for url in origins:
            host = urlsplit(url).netloc
            hostname, _port = split_domain_port(host)
            if hostname and hostname not in hosts:
                hosts.append(hostname)
            if hostname and config.USES_SUBDOMAIN_ROUTING and f"web.{hostname}" not in hosts:
                hosts.append(f"web.{hostname}")
    return hosts


def is_public_host(request_host: str, config: ArchiveBoxBaseConfig, *, explicit: bool = False) -> bool:
    # Django compares IPv6 hosts with their brackets intact. URL parsing
    # strips them, so use the same parser as request.get_host() for admission.
    hostname, _port = split_domain_port(request_host)
    if not hostname:
        return False
    patterns = get_public_host_patterns(config)
    # '*' admits public requests, but does not turn serving files by original domain
    # hosts into UI aliases or allow every website to embed archive viewers.
    if explicit:
        patterns = [host for host in patterns if host != "*"]
    return validate_host(hostname.rstrip("."), patterns)


def get_public_viewer_origins(request=None, config: ArchiveBoxBaseConfig | None = None) -> list[str]:
    """Exact configured UI origins for trusted snapshot frame ancestors."""
    config = config or (get_request_config(request) if request is not None else get_config())
    origins = [
        build_web_url(request=request, config=config),
        build_admin_url(request=request, config=config),
        get_base_url(request=request, config=config),
        *configured_base_urls(config.BASE_URL),
    ]
    base = urlsplit(get_base_url(request=request, config=config))
    port = str(base.port) if base.port else None
    for host in get_public_host_patterns(config):
        if host == "*":
            continue
        # Django's leading dot means the named domain and its subdomains.
        hostname, configured_port = split_domain_port(host.lstrip("."))
        if not hostname:
            continue
        names = (hostname, f"*.{hostname}") if host.startswith(".") else (hostname,)
        origins.extend(f"{base.scheme}://{_with_port(name, configured_port or port)}" for name in names)
    return list(dict.fromkeys(origin for origin in origins if origin))


def is_allowed_archivebox_redirect_url(url: str | None, request=None, config: ArchiveBoxBaseConfig | None = None) -> bool:
    """Allow login redirects to this host or to the explicit ArchiveBox BASE_URL family.

    Django already rejects arbitrary absolute ``next=`` URLs for the current host.
    ArchiveBox also has legitimate cross-subdomain handoffs (admin/web/api/snap-*),
    but only when BASE_URL is pinned. Without an explicit BASE_URL we do not widen
    trust based on a request Host header that may be user supplied.
    """
    if not url:
        return False

    require_https = bool(request and request.is_secure())
    request_host = request.get_host() if request else ""
    if url_has_allowed_host_and_scheme(url=url, allowed_hosts={request_host}, require_https=require_https):
        return True

    parsed = urlparse(url)
    if not parsed.netloc:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if require_https and parsed.scheme != "https":
        return False
    if parsed.username or parsed.password:
        return False

    config = config or get_config()
    base_url = request_base_url(request, config) or normalize_base_url(config.BASE_URL)
    if not base_url:
        return False

    base_host, base_port = split_host_port(urlparse(base_url).netloc)
    if not base_host:
        return False

    redirect_host = (parsed.hostname or "").lower()
    if redirect_host != base_host and not redirect_host.endswith(f".{base_host}"):
        return False

    try:
        redirect_port = str(parsed.port) if parsed.port else None
    except ValueError:
        return False
    if base_port:
        return redirect_port == base_port
    return redirect_port is None


def _scheme_from_request(request=None, config: ArchiveBoxBaseConfig | None = None) -> str:
    config = config or get_config()
    override = request_base_url(request, config) or normalize_base_url(config.BASE_URL)
    if override:
        return urlparse(override).scheme
    if request:
        return request.scheme
    return "http"


def _build_base_url_for_host(host: str, request=None, config: ArchiveBoxBaseConfig | None = None) -> str:
    if not host:
        return ""
    scheme = _scheme_from_request(request, config=config)
    return f"{scheme}://{host}"


def get_admin_base_url(request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return request_base_url(request, config) or get_base_url(request=request, config=config)
    return _build_base_url_for_host(_build_base_host("admin", request=request, config=config), request=request, config=config)


def get_web_base_url(request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return get_base_url(request=request, config=config)
    return _build_base_url_for_host(_build_base_host("web", request=request, config=config), request=request, config=config)


def get_api_base_url(request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return request_base_url(request, config) or get_base_url(request=request, config=config)
    return _build_base_url_for_host(_build_base_host("api", request=request, config=config), request=request, config=config)


def get_snapshot_base_url(snapshot_id: str, request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not config.USES_SUBDOMAIN_ROUTING:
        return _build_url(get_web_base_url(request=request, config=config), f"/snapshot/{str(snapshot_id).replace('-', '')}")
    return _build_base_url_for_host(
        _build_base_host(get_snapshot_subdomain(snapshot_id), request=request, config=config),
        request=request,
        config=config,
    )


def build_admin_url(path: str = "", request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    return _build_url(get_admin_base_url(request, config=config, **config_kwargs), path)


def build_web_url(path: str = "", request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    return _build_url(get_web_base_url(request, config=config, **config_kwargs), path)


def build_snapshot_url(
    snapshot_id: str,
    path: str = "",
    request=None,
    config: ArchiveBoxBaseConfig | None = None,
    **config_kwargs: Any,
) -> str:
    # `path` is a filesystem-relative output path, not an already-encoded URL.
    # In particular, wget can save literal `%3A` in filenames; emitting that
    # unchanged makes the browser request `:`, which cannot match the file.
    output_path = quote(str(path).lstrip("/"), safe=_URL_PATH_SAFE)
    return _build_url(get_snapshot_base_url(snapshot_id, request=request, config=config, **config_kwargs), output_path)


def build_snapshot_detail_path(archive_path: str, output_path: str = "", prefix: str = "/") -> str:
    """Build the live Django snapshot-detail path and optional output anchor."""
    normalized_archive_path = quote(str(archive_path or "").strip("/"), safe=_URL_PATH_SAFE)
    detail_path = f"{prefix}{normalized_archive_path}"
    normalized_output_path = str(output_path or "").lstrip("#/")
    if not normalized_output_path:
        return detail_path
    fragment = quote(normalized_output_path, safe=_URL_FRAGMENT_SAFE)
    return f"{detail_path}#{fragment}"


def build_snapshot_index_path(archive_path: str, output_path: str = "", prefix: str = "/") -> str:
    """Build a path to the literal exported ``index.html`` snapshot file."""
    normalized_archive_path = quote(str(archive_path or "").strip("/"), safe=_URL_PATH_SAFE)
    index_path = f"{prefix}{normalized_archive_path}/index.html"
    normalized_output_path = str(output_path or "").lstrip("#/")
    if not normalized_output_path:
        return index_path
    fragment = quote(normalized_output_path, safe=_URL_FRAGMENT_SAFE)
    return f"{index_path}#{fragment}"


def get_snapshot_output_anchor(plugin: str, output_path: str) -> str:
    """Map root-relative legacy outputs to the plugin card that displays them."""
    normalized_output_path = str(output_path or "").lstrip("/")
    return normalized_output_path if normalized_output_path.startswith(f"{plugin}/") else plugin


def build_snapshot_detail_url(
    archive_path: Snapshot | str,
    output_path: str = "",
    request=None,
    config: ArchiveBoxBaseConfig | None = None,
    **config_kwargs: Any,
) -> str:
    """Link to snapshot detail, accepting precomputed paths for projected rows."""
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if not isinstance(archive_path, str):
        snapshot = archive_path
        # With the control plane off, /web/ is deliberately unavailable.
        # Use the actual ID even for legacy archives whose paths end in a timestamp.
        if not config.CONTROL_PLANE_ENABLED:
            return build_snapshot_url(str(snapshot.id), request=request, config=config) + build_snapshot_detail_path("", output_path)
        archive_path = snapshot.archive_path_from_db
    return build_web_url(
        build_snapshot_detail_path(archive_path, output_path=output_path),
        request=request,
        config=config,
    )


def domain_favicon_url(url):
    """Ask the installed list icon provider for a shared URL without loading results."""
    from archivebox.core.domain_grouping import domain_authority_from_key, domain_key_from_url
    from archivebox.plugins.discovery import plugin_module, get_snapshot_role_names

    if key := domain_key_from_url(url):
        for name in get_snapshot_role_names("list_icon"):
            if helper := getattr(plugin_module(name, "views"), "domain_favicon_url", None):
                return helper(domain_authority_from_key(key))
    return ""


def build_snapshot_role_output_url(
    snapshot,
    role: str,
    request=None,
    config: ArchiveBoxBaseConfig | None = None,
    archive_results=None,
    fallback_to_default: bool = False,
    **config_kwargs: Any,
) -> str:
    """Build the first available output URL for a plugin-owned snapshot role."""
    from archivebox.plugins.discovery import get_plugin_default_output_path, get_snapshot_role_names

    # Dynamic plugin lists lack per-row manifests. Resolve icons only when
    # visible, leaving static exports and explicit result links unchanged.
    if role == "list_icon" and archive_results is None and (url := domain_favicon_url(snapshot.url)):
        return url
    for plugin in get_snapshot_role_names(role):
        output_path = snapshot.plugin_output_path(plugin, archive_results=archive_results)
        if not output_path and fallback_to_default:
            output_path = get_plugin_default_output_path(plugin)
        if output_path:
            return build_snapshot_url(str(snapshot.id), output_path, request=request, config=config, **config_kwargs)
    return ""


def build_snapshot_files_url(
    snapshot_id: str,
    path: str = "",
    request=None,
    config: ArchiveBoxBaseConfig | None = None,
    *,
    browse_mode: str = "",
    browse_paths: tuple[str, ...] = (),
    browse_selection: str = "",
    browse_filter: str = "",
    browse_sort: str = "",
    browse_type: str = "",
    browse_focus: str = "",
    card: str = "",
    previewer: str = "",
    previewer_params: dict[str, str] | None = None,
    detail_url: str = "",
    **config_kwargs: Any,
) -> str:
    """Open a directory directly or embed the identical selection in a detail URL."""
    params = [("files", "1")]
    if browse_mode:
        params.append(("browse_mode", browse_mode))
    params.extend(("browse_path", item) for item in browse_paths)
    for key, value in (
        ("browse_selection", browse_selection),
        ("browse_filter", browse_filter),
        ("browse_sort", browse_sort),
        ("browse_type", browse_type),
    ):
        if value:
            params.append((key, value))
    if browse_focus:
        params.append(("browse_focus", browse_focus))
    if previewer:
        params.append(("previewer", previewer))
        params.extend((f"previewer_{key}", value) for key, value in (previewer_params or {}).items())
    elif card:
        params.append(("card", card))
    if detail_url:
        parts = urlsplit(detail_url)
        folder = quote(path.strip("/"), safe=_URL_PATH_SAFE)
        fragment = (folder + "/" if folder else "") + "?" + urlencode(params)
        return urlunsplit(parts._replace(fragment=fragment))
    parts = urlsplit(build_snapshot_url(snapshot_id, path, request=request, config=config, **config_kwargs))
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/", query=urlencode(params)))


def build_snapshot_zip_url(
    snapshot_id: str,
    path: str = "",
    request=None,
    config: ArchiveBoxBaseConfig | None = None,
    **config_kwargs: Any,
) -> str:
    """Build a request-aware ZIP download URL for a snapshot directory."""
    files_url = build_snapshot_files_url(snapshot_id, path, request=request, config=config, **config_kwargs)
    return _replace_url_query_params(files_url, download="zip")


def build_original_url(domain: str, path: str = "", request=None, config: ArchiveBoxBaseConfig | None = None, **config_kwargs: Any) -> str:
    config = config or (get_request_config(request) if request is not None else get_config(**config_kwargs))
    if config.USES_SUBDOMAIN_ROUTING:
        base_url = _build_base_url_for_host(get_original_host(domain, config=config, request=request), request=request, config=config)
        return _build_url(base_url, path or "/")
    base_url = _build_url(get_web_base_url(request=request, config=config), f"/original/{domain}")
    return _build_url(base_url, path)


def _build_url(base_url: str, path: str) -> str:
    if not base_url:
        if not path:
            return ""
        return path if path.startswith("/") else f"/{path}"
    if not path:
        return base_url
    return f"{base_url}{path if path.startswith('/') else f'/{path}'}"


def _replace_url_query_params(url: str, **params: str) -> str:
    parts = urlsplit(url)
    replacement_keys = set(params)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key not in replacement_keys]
    query.extend((key, value) for key, value in params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
