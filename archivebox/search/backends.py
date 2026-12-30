__package__ = "archivebox.search"

from functools import cache
from typing import Any

import django_search_backends

from archivebox.config.common import ArchiveBoxBaseConfig, get_config


def iter_backend_content_ids(command, query, *, environ, timeout, stop_event=None, paginate_words=False, progress=None):
    """Read raw full-text hits through the provider's streaming interface."""
    from archivebox.plugins.discovery import get_plugin_app

    ids = django_search_backends.iter_backend_content_ids(
        get_plugin_app(command.plugin_name),
        query,
        environ=environ,
        timeout=timeout,
        stop_event=stop_event,
        paginate_words=paginate_words,
        progress=progress,
        backend_name=command.plugin_name,
    )
    if ids is not None:
        return ids

    from abx_dl.execution import iter_plugin_command
    from archivebox.config.constants import CONSTANTS

    return iter_plugin_command(
        command,
        arguments={"query": query, "search_mode": "contents"},
        env=environ,
        cwd=CONSTANTS.DATA_DIR,
        timeout=timeout,
        stop_event=stop_event,
    )


@cache
def _search_backends():
    # Discovery is shared across requests. Scan eligibility depends on the
    # collection's configuration and must be checked on each lookup.
    from archivebox.plugins.discovery import get_search_backends

    return get_search_backends()


def get_available_backends(config=None) -> dict:
    return django_search_backends.get_available_backends(_search_backends(), config or get_config())


def get_backend(config: ArchiveBoxBaseConfig | dict[str, Any] | None = None, **config_kwargs: Any) -> Any:
    return django_search_backends.get_backend(_search_backends(), config or get_config(**config_kwargs))


def external_search_providers(request):
    from archivebox.plugins.discovery import get_plugin_apps, get_plugin_catalog
    from archivebox.search.language import plugin_operators

    operators = {plugin.name: key for key, (plugin, _, _) in plugin_operators().items()}
    # Share the enabled provider list between direct links and the live search
    # form. A disabled plugin must no longer claim its operator.
    return {
        name: operators.get(name, "")
        for name, app in get_plugin_apps().items()
        if hasattr(app, "stream_external_snapshots") and request.archivebox_config.get(get_plugin_catalog()[name].enabled_key, True)
    }


def external_query(query, providers):
    """Extract provider restrictions from a normal search expression."""
    import json
    from django_search_query_language import Expr, Term, leaves
    from archivebox.search.language import parse

    fields = {key: name for name, key in providers.items() if key}
    if not any(key + ":" in query.lower() for key in fields):
        return None, set(), query

    # A remote service may accept fields unknown to the local Snapshot model.
    # The existing parser's unrestricted field mode keeps these operands intact.
    tree = parse(query, django=True)
    terms = tree.args if isinstance(tree, Expr) and tree.op == "and" else (tree,)
    sources, remaining = set(), []
    provider = None

    def render(node):
        if isinstance(node, Term):
            if node.field == "word":
                return node.value
            if node.field == "literal":
                return json.dumps(node.value, ensure_ascii=False)
            value = json.dumps(node.value, ensure_ascii=False) if any(c in node.value for c in ' ()~"\\\t\n') else node.value
            return f"{node.field}:{value}"
        if node.op == "not":
            return "~" + render(node.args[0])
        return "(" + (" " + node.op.upper() + " ").join(map(render, node.args)) + ")"

    for term in terms:
        if not any(t.field.lower() in fields for t in leaves(term)):
            remaining.append(term)
            continue
        # A selector may narrow a whole query or combine alternative sources.
        # Never broaden an ambiguous OR or negative selector into a broadcast.
        group = term.args if isinstance(term, Expr) and term.op == "or" else (term,)
        for item in group:
            if not isinstance(item, Term) or item.field.lower() not in fields:
                raise ValueError("Choose the search source outside the expression")
            name = fields[item.field.lower()]
            if provider and name != provider:
                raise ValueError("Choose one search provider")
            provider = name
            sources.add(item.value.lower())
    return provider, sources, " ".join(map(render, remaining)) if provider else query


def external_snapshots(request, url=None):
    return list(iter_external_snapshots(request, url))


def iter_external_snapshots(request, url=None, *, stop_event=None):
    """Fetch display-only rows from enabled application plugins for admin search."""
    import hashlib
    import logging
    from urllib.parse import urlsplit

    from django.core.cache import caches
    from django.http import QueryDict
    from django.utils.dateparse import parse_datetime

    from archivebox.core.permissions import normalize_permissions
    from archivebox.core.routes_util import domain_favicon_url
    from archivebox.plugins.discovery import get_plugin_apps, get_plugin_catalog
    from archivebox.search.views import get_admin_search_cache_key
    from django_search_stream import SEARCH_RESULT_CACHE_TTL

    params = QueryDict(urlsplit(url).query) if url else request.GET
    # Local folder, tag and permission filters have no meaning on another
    # server. Never forward a scoped query, an action or a public request.
    if request.method != "GET" or not request.user.is_staff or not (params.get("q") or params.get("external")):
        return []
    if params.get("viewer", "list") not in ("list", "grid") or set(params) - {
        "q",
        "search_mode",
        "external",
        "viewer",
        "p",
        "o",
        "sidebar",
        "sidebar_sort",
    }:
        return []

    def http_url(value):
        if not isinstance(value, str):
            return ""
        try:
            parsed = urlsplit(value)
        except ValueError:
            return ""
        return value if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username else ""

    selected = params.get("external")
    config = request.archivebox_config
    for name, app in get_plugin_apps().items():
        # Streaming providers are opt-in. Never run them while rendering the
        # initial list, following pagination, or completing a local search.
        if selected and (selected != name or stop_event is None):
            continue
        search = getattr(app, "stream_external_snapshots" if selected else "search_external_snapshots", None)
        if not search or not config.get(get_plugin_catalog()[name].enabled_key, True):
            continue
        # Keep remote data out of the local UUID stream. A backend can change
        # its cache scope when sharing grants change, even within the same TTL.
        scope = getattr(app, "external_search_cache_key", None)
        try:
            version = scope(user=request.user, config=config) if scope else request.user.is_superuser
            key = f"{get_admin_search_cache_key(request, url)}:external:{name}:{version}"
            cache = caches["search_results"]
            hits = None if selected else cache.get(key)
            if hits is None:
                hits = []
                options = {"stop_event": stop_event} if selected else {}
                query = params.get("q", "")
                if selected:
                    provider, sources, query = external_query(query, external_search_providers(request))
                    if provider:
                        if provider != selected:
                            return
                        options["sources"] = sources
                for item in search(query, search_mode=params.get("search_mode") or "query", user=request.user, config=config, **options):
                    if not (target := http_url(item.get("snapshot_url"))) or not item.get("external_server"):
                        continue
                    original = http_url(item.get("url")) or target
                    host = (urlsplit(original).hostname or "").removeprefix("www.")
                    hit = {
                        "host": host,
                        "hue": int(hashlib.sha256(host.encode()).hexdigest()[:6], 16) % 360,
                        "external_server": str(item["external_server"]),
                        # An omitted permission must not inherit the local default.
                        "permissions": normalize_permissions(item.get("permissions"), default=""),
                        "snapshot_url": target,
                        "url": original,
                        "title": item.get("title") or original,
                        "created_at": parse_datetime(item["created_at"]) if item.get("created_at") else None,
                        **{field: http_url(item.get(field)) for field in ("thumbnail_url", "favicon_url", "preview_url")},
                    }
                    # Use the local icon cache for results without media. Never
                    # contact the original site just because a peer listed it.
                    if not (hit["thumbnail_url"] or hit["preview_url"] or hit["favicon_url"]):
                        hit["favicon_url"] = domain_favicon_url(original)
                    if selected:
                        # Only the selected plugin renders its own per-result actions.
                        # Keep this data out of shared caches and HTTP link fields.
                        hit["metadata"] = item.get("metadata")
                        hit["plugin_data"] = item.get("plugin_data")
                        yield hit
                    else:
                        hits.append(hit)
                if not selected:
                    cache.set(key, hits, SEARCH_RESULT_CACHE_TTL)
            yield from hits
        except Exception:
            logging.getLogger(__name__).exception("External search failed for %s", name)
