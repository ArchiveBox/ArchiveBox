__package__ = "archivebox.search"

from copy import copy
from functools import partial
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import connections
from django.db.models import Case, CharField, Q, Value, When
from django.db.models.functions import Cast
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, QueryDict, StreamingHttpResponse

from django_abx_search.backends import MAX_SEARCH_RANK_IDS, iter_filtered_search_result_ids, normalize_uuid
from django_abx_search.stream import (
    search_cache_key,
    sql_page_key,
    external_search_stream_response,
    render_search_fragment,
    search_stream_response,
)
from django_abx_search.stream import search_state as get_search_state

from archivebox.search.progress import SearchProgress
from archivebox.search.config import get_search_mode, get_search_mode_base
from archivebox.misc.util import equivalent_urls
from django_abx_search.stream.queryset import iter_search_matches
from django_abx_search.pagination.prefetch import iter_ranked_ids
from archivebox.search.language import owner_predicate, url_prefix_upper_bound
from archivebox.search.query import (
    IncompleteSearch,
    crawl_config_values_search_wave,
    iter_query_search_ids,
    url_search_q,
)


search_state = partial(get_search_state, cache_alias="search_results", generation_header="X-ArchiveBox-Search-Generation")


def streamed_page_ids(request):
    if preview := getattr(request, "_archivebox_search_preview", None):
        return [preview]
    token = request.headers.get("X-ArchiveBox-Search-Page")
    if token and len(token) == 32:
        state = search_state(request, sql_page_key(request, request.get_full_path(), token, prefix="abx:sql-page:"))
        if state is not None:
            return [UUID(pk) for pk in state["ids"]]
    return None


def _search_params(request, query):
    params = QueryDict(query, mutable=True)
    if params.get("search_mode") == "query":
        params.pop("search_mode")
    return params, get_search_mode(params.get("search_mode") or "query", config=request.archivebox_config)


def get_admin_search_cache_key(request, url: str | None = None) -> str:
    """Keep the same authorized membership across Library layouts and sorts."""
    from django.urls import reverse
    from archivebox.exports.queryset import SIDEBAR_LABEL_PARAMS

    target = urlsplit(url or request.get_full_path())
    path = reverse("admin:core_snapshot_changelist") if target.path == reverse("admin:grid") else target.path
    params, mode = _search_params(request, target.query)
    return search_cache_key(
        path,
        params,
        prefix="abx:admin-search:",
        scope={"mode": mode, "user": str(request.user.pk or "anon")},
        exclude=("o", "p", "sidebar", "sidebar_sort", *SIDEBAR_LABEL_PARAMS),
    )


def get_public_search_cache_key(request, url: str | None = None) -> str:
    """Keep streamed IDs, counts and pagination local to the viewer."""
    target = urlsplit(url or request.get_full_path())
    params, mode = _search_params(request, target.query)
    return search_cache_key(
        target.path,
        params,
        prefix="abx:public-search:",
        scope={"mode": mode, "viewer": request.user.pk if request.user.is_active else None},
        exclude=("page", "sidebar"),
    )


def get_cached_search_state(request, *, public: bool):
    key = get_public_search_cache_key if public else get_admin_search_cache_key
    cached = search_state(request, key(request))
    return cached if isinstance(cached, dict) else None


def iter_url_search_prefixes(query: str):
    """Yield URL prefixes that can use indexed startswith scans for common search input."""
    query = query.strip().lower()
    if not query or any(char.isspace() for char in query):
        return

    prefixes = []

    def add(prefix: str):
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)

    # For a bare hostname, prefer its domain boundary to lexical lookalikes
    # such as example.com-news.test. Reuse the existing indexed, filtered
    # prefix scan; retain every original wave below for complete recall.
    if "://" not in query and "." in query and not any(char in query for char in "/:?#@"):
        for scheme in ("https://", "http://"):
            add(f"{scheme}{query}/")
            alternate = query[4:] if query.startswith("www.") else f"www.{query}"
            add(f"{scheme}{alternate}/")

    add(query)
    if "://" in query:
        parsed = urlsplit(query)
        if parsed.scheme and parsed.netloc:
            host = parsed.netloc
            path = parsed.path or ""
            if parsed.query:
                path = f"{path}?{parsed.query}"
            if host.startswith("www."):
                add(f"{parsed.scheme}://{host[4:]}{path}")
            else:
                add(f"{parsed.scheme}://www.{host}{path}")
    else:
        trimmed = query.lstrip("/")
        for scheme in ("https://", "http://"):
            add(f"{scheme}{trimmed}")
            if trimmed.startswith("www."):
                add(f"{scheme}{trimmed[4:]}")
            else:
                add(f"{scheme}www.{trimmed}")

    yield from prefixes


def url_prefix_predicate(prefix, db):
    # A bytewise range uses SQLite's URL index. PostgreSQL collations need
    # a prefix LIKE so comparison semantics agree with its pattern index.
    if connections[db].vendor == "sqlite":
        return Q(url__gte=prefix, url__lt=url_prefix_upper_bound(prefix))
    return Q(url__startswith=prefix)


def iter_meta_search_ids(query, queryset, *, limit=None, stop_event=None, public=False, progress=None):
    """Yield the same URL, scalar and JSON ranks as the settled Meta page."""
    waves = ((queryset, wave) for wave in metadata_waves(query, queryset, prefixes=True, public=public))
    yield from iter_ranked_ids(waves, ("url", "pk"), limit=limit, stop_event=stop_event, parallel=True, progress=progress)


def metadata_waves(query, queryset, *, prefixes=False, public=False):
    from archivebox.core.models import SnapshotTag, Tag

    if prefixes:
        for spelling in equivalent_urls(query):
            for prefix in iter_url_search_prefixes(spelling):
                predicate = url_prefix_predicate(prefix, queryset.db)
                # Adding/removing www can yield a URL that does not contain
                # the submitted string. Such a hint needs the full predicate
                # to prove membership before it can be displayed.
                if spelling not in prefix and (not spelling.isascii() or spelling.lower() not in prefix):
                    predicate &= Q(*metadata_waves(query, queryset, public=public), _connector=Q.OR)
                yield predicate
    try:
        snapshot_id = UUID(query)
    except ValueError:
        pass
    else:
        yield Q(pk=snapshot_id)

    yield Q(timestamp__startswith=query) | Q(title__istartswith=query)
    yield url_search_q(query)
    yield Q(title__icontains=query)
    # A membership subquery keeps a snapshot with several matching tags
    # in exactly one position without joining or grouping the outer sort.
    tags = Tag.objects.using(queryset.db).filter(name__icontains=query).order_by()
    tag_ids = (
        tags.values_list(Cast("pk", output_field=CharField()), flat=True)
        if connections[queryset.db].vendor == "sqlite"
        else tags.values("pk")
    )
    links = SnapshotTag.objects.using(queryset.db).filter(tag_id__in=tag_ids).order_by()
    yield Q(pk__in=links.values("snapshot_id"))
    if public:
        return
    yield Q(notes__icontains=query)
    yield Q(crawl__notes__icontains=query) | Q(crawl__label__icontains=query) | owner_predicate(Q(username=query))
    config_wave = crawl_config_values_search_wave(query, crawl_ids=queryset.order_by().values("crawl_id"))
    if config_wave is not None:
        yield config_wave


def metadata_queryset(queryset, query, *, ranked, public=False):
    """Keep metadata scope and priority in SQL, including legacy Meta searches."""
    matches = queryset.filter(Q(*metadata_waves(query, queryset, public=public), _connector=Q.OR))
    if not ranked:
        return matches
    priorities = list(metadata_waves(query, queryset, prefixes=True, public=public))[:-1]
    rank = Case(*(When(wave, then=Value(i)) for i, wave in enumerate(priorities)), default=Value(len(priorities)))
    return matches.alias(search_rank=rank).order_by("search_rank", "url", "pk")


def snapshot_search_queryset(queryset, query, *, search_mode, ranked, settled, public):
    """Use the full SQL predicate when available. A cached preview alone may omit later pages."""
    if search_mode == "query":
        from archivebox.search.interpreter import sql_snapshot_search

        return sql_snapshot_search(queryset, query, public=public, ranked=ranked, settled=settled)
    if search_mode == "meta" and settled:
        return metadata_queryset(queryset, query, public=public, ranked=ranked)
    return None


def iter_search_result_ids(query, base_queryset, *, search_mode, config, stop_event=None, progress=None, allow_search_fallback=False):
    """Yield filtered Snapshot IDs from the selected search provider."""
    search_mode_base = get_search_mode_base(search_mode, config=config)
    if search_mode_base == "query":
        from archivebox.search.interpreter import SnapshotSearch

        search = SnapshotSearch(
            base_queryset,
            query,
            config=config,
            stop_event=stop_event,
            progress=progress,
            streaming=True,
            allow_search_fallback=allow_search_fallback,
        )
        yield from search.stream()
        if search.partial:
            raise IncompleteSearch
        return
    if search_mode_base == "url":
        chunk_size = 64 if connections[base_queryset.db].vendor == "sqlite" else 1000
        provider = base_queryset.filter(url_search_q(query.strip())).values_list("pk", flat=True).iterator(chunk_size=chunk_size)
    elif search_mode_base == "meta":
        provider = iter_meta_search_ids(query, base_queryset, progress=progress)
    else:
        provider = iter_query_search_ids(
            query,
            search_mode=search_mode,
            config=config,
            stop_event=stop_event,
            scope=base_queryset,
            progress=progress,
            report_partial=True,
        )
    try:
        # The SQL providers already apply the caller's scope. Rechecking them
        # would buffer matches and repeat the same joins.
        if search_mode_base == "meta":
            yield from map(normalize_uuid, provider)
        elif search_mode_base == "url":
            seen = set()
            for pk in provider:
                snapshot_id = normalize_uuid(pk)
                if snapshot_id and snapshot_id not in seen:
                    seen.add(snapshot_id)
                    yield snapshot_id
        else:
            yield from iter_filtered_search_result_ids(
                provider,
                base_queryset,
                normalize=normalize_uuid,
                batch_size=MAX_SEARCH_RANK_IDS,
            )
    finally:
        provider.close()


def snapshot_search_stream_response(
    query,
    base_queryset,
    *,
    search_mode,
    config,
    cache_key,
    thread_name,
    public=False,
    list_request=None,
    ordered_page=False,
    report_work=False,
    allow_search_fallback=False,
):
    """Stream Snapshot search progress and cache matching IDs for a list view."""
    params = QueryDict(urlsplit(list_request[1]).query) if list_request else QueryDict()
    requested_sort = "o" in params
    external = bool(not public and params.get("external"))
    if not query and not external:
        return StreamingHttpResponse((), content_type="text/plain")

    progress = SearchProgress() if report_work == "2" else None
    search = None
    page_query = None
    ranked_query = None
    page_token = None
    # SQL pagination belongs to the local list. Providers serialize each
    # match in discovery order and remote fragments contain no local IDs.
    local_page = not external
    if local_page and search_mode == "query":
        from archivebox.search.interpreter import SnapshotSearch

        try:
            search = SnapshotSearch(
                base_queryset,
                query,
                config=config,
                public=public,
                streaming=True,
                allow_search_fallback=allow_search_fallback,
                progress=progress,
            )
        except (ValueError, ValidationError) as err:
            return HttpResponseBadRequest(str(err), content_type="text/plain")
        page_query = search.sql_queryset(
            ranked=not base_queryset.query.order_by if not ordered_page or not list_request else not requested_sort,
        )
        if page_query is None:
            ranked_query = search.sql_queryset(ranked=True, settled=True)
    elif local_page and search_mode == "meta":
        ranked_query = metadata_queryset(
            base_queryset,
            query,
            public=public,
            ranked=not requested_sort,
        )
    elif search_mode == "url":
        page_query = base_queryset.filter(url_search_q(query.strip()))

    if page_query is not None:
        if not ordered_page or not list_request:
            return HttpResponse(status=204)
        request, list_url = list_request
        page_token = uuid4().hex
        cache_key = sql_page_key(request, list_url, page_token, prefix="abx:sql-page:")
    elif ranked_query is None and (search is not None or ordered_page):
        # Membership is shared across column sorts. The changelist orders the
        # entire confirmed queryset, including hits found after the first page.
        base_queryset = base_queryset.order_by()
        if search is not None:
            search.scope = base_queryset

    generation = uuid4().hex

    stream_fragments = bool(list_request and list_request[0].headers.get("X-ArchiveBox-Search-Fragments") == "1")
    preview_only = bool(ordered_page and list_request and list_request[0].headers.get("X-ArchiveBox-Search-First-Row") == "1")
    page_size = config.SNAPSHOTS_PER_PAGE
    # A bookmarked remote-only page must know the remote count before
    # Django validates its number, even when local search state expired.
    numbered = "p" in params

    def render_fragment(phase, cursor, ids=(), *, done=False, indexed_match=None, external=()):
        # Use the normal list renderer for these same authorized results.
        # A second HTTP request would compete with this stream's own slot.
        from django.urls import reverse

        assert list_request is not None
        request, list_url = list_request
        allowed = (reverse("public-index"),) if public else (reverse("admin:core_snapshot_changelist"), reverse("admin:grid"))
        # A missing fragment sends the stream's normal error message. Keep
        # useful rows from other servers even if a slower provider failed.
        if not cursor and not external and getattr(request, "_archivebox_external_error", False):
            return None
        fragment = copy(request)
        # A preview can already have a complete SQL queryset while the
        # submitted search is still replacing its provisional rows.
        fragment.search_stream_pending = local_page and not done
        fragment._archivebox_search_preview = indexed_match
        fragment._archivebox_external = external
        if isinstance(cursor, int):
            fragment._archivebox_external_offset = cursor
        if done and ordered_page and ranked_query is not None:
            # A subsequent navigation must rerun SQL with its own permissions and ordering.
            fragment._archivebox_sql_page = ids
        return render_search_fragment(
            fragment,
            list_url,
            phase=phase,
            cursor=cursor,
            generation=generation,
            allowed_paths=allowed,
            header_prefix="X-ArchiveBox-Search-",
            page_token=page_token,
            refresh_user=not public and stream_fragments,
        )

    def matches(stop_event):
        if ranked_query is not None and stream_fragments and not ordered_page:
            # The bookmarked page uses its own SQL slice and requests
            # a footer only if that slice includes a lookahead.
            return
        yield from iter_search_matches(
            stop_event,
            page_query=page_query,
            ranked_query=ranked_query,
            page_size=page_size,
            requested_sort=requested_sort,
            fragments=stream_fragments,
            search=search,
            ranked_ids=partial(iter_meta_search_ids, query, base_queryset, public=public, progress=progress),
            result_ids=partial(
                iter_search_result_ids,
                query,
                base_queryset,
                search_mode=search_mode,
                config=config,
                stop_event=stop_event,
                progress=progress,
            ),
            normalize=normalize_uuid,
            progress=progress,
        )

    if external and list_request:
        from archivebox.search.backends import iter_external_snapshots

        response = external_search_stream_response(
            partial(iter_external_snapshots, *list_request),
            render_fragment=render_fragment,
            progress=progress,
            thread_name=thread_name,
            header_prefix="X-ArchiveBox-Search-",
            generation=generation,
            error_message="Could not load snapshot results",
        )
        setattr(response, "_archivebox_defer_stream_end", True)
        return response

    extra_results = None
    if stream_fragments and not public and list_request and not numbered:
        from archivebox.search.backends import iter_external_snapshots

        extra_results = partial(list, iter_external_snapshots(*list_request))

    response = search_stream_response(
        matches,
        cache_key=cache_key,
        generation=generation,
        cache_alias="search_results",
        header_prefix="X-ArchiveBox-Search-",
        page_token=page_token,
        render_fragment=render_fragment if stream_fragments or preview_only else None,
        preview_only=preview_only and not stream_fragments,
        page_size=page_size,
        requested_sort=requested_sort,
        using=base_queryset.db,
        thread_name=thread_name,
        progress=progress,
        batch_progress=(lambda: search.archive_batch) if report_work == "1" and search else None,
        trace=progress.mark_first_result if progress and progress.first_result_trace is not None else None,
        on_close=progress.print_first_result_trace if progress else None,
        extra_results=extra_results,
    )
    setattr(response, "_archivebox_defer_stream_end", True)
    return response


def stream_target_matches(request, search_url, query, mode):
    # The client includes its list URL to preserve filters and pagination.
    # Never let a producer fill a different expression's membership cache.
    params = QueryDict(urlsplit(search_url).query)
    return (params.get("q") or "").strip() == query and get_search_mode(
        params.get("search_mode") or "query",
        config=request.archivebox_config,
    ) == mode


def snapshot_view_scope(request, list_url, *, model_admin=None, ordered=False, include_search=False):
    """Use the list's own filters for both matching and value suggestions."""
    target = urlsplit(list_url)
    filtered = copy(request)
    filtered.path = filtered.path_info = target.path
    filtered.GET = QueryDict(target.query, mutable=True)
    # Suggestions and search producers supply their own expression. A viewer
    # needs the list's actual search membership, independent of pagination.
    if include_search:
        from django.urls import resolve

        filtered.resolver_match = resolve(target.path)
        # get_full_path() reads META. The search cache belongs to the
        # original list URL, never to the viewer's cursor or batch.
        filtered.META = {**request.META, "QUERY_STRING": target.query}
    else:
        filtered.GET.pop("q", None)
        filtered.GET.pop("search_mode", None)
    for key in ("p", "page", "search_url"):
        filtered.GET.pop(key, None)
    if model_admin is None:
        from archivebox.core.views import PublicIndexView

        view = PublicIndexView()
        view.setup(filtered)
        qs = view.get_queryset().defer(None).select_related(None)
        return qs.order_by(*(view.ordering or ()), "pk") if ordered else qs.order_by()

    # SnapshotAdmin uses the current request to render columns. A per-request
    # copy keeps simultaneous streams and keystrokes off the shared admin object.
    scoped_admin = copy(model_admin)
    scoped_admin.request = filtered
    filtered._archivebox_search_filter_only = True
    qs = scoped_admin.get_changelist_instance(filtered).queryset
    return qs if ordered or "o" in filtered.GET else qs.order_by()


def wants_streamed_page(request, list_url):
    params = QueryDict(urlsplit(list_url).query)
    return request.headers.get("X-ArchiveBox-Search-Page") == "first" and not any(k in params for k in ("all", "page", "p"))


def snapshot_search_stream_view(request, *, model_admin=None):
    """Use the route's trusted admin instance to scope both search and cache."""
    from archivebox.config.common import get_request_config

    public = model_admin is None
    config = getattr(request, "archivebox_config", None) or get_request_config(request, resolve_plugins=False)
    if public and not request.user.is_authenticated and not config.PUBLIC_INDEX:
        return HttpResponseForbidden("Public index is disabled")

    query = (request.GET.get("q") or "").strip()
    search_mode = get_search_mode(request.GET.get("search_mode") or "query", config=config)
    search_url = request.GET.get("search_url") or request.get_full_path()
    if not stream_target_matches(request, search_url, query, search_mode):
        return HttpResponseBadRequest("Search expression and result URL disagree.", content_type="text/plain")
    if not public and request.user.is_staff and ":" in query:
        from archivebox.search.backends import external_search_providers
        from django_abx_search.language import external_query

        try:
            provider, _, _ = external_query(query, external_search_providers(request))
        except ValueError as error:
            return HttpResponseBadRequest(str(error), content_type="text/plain")
        if provider:
            url = urlsplit(search_url)
            params = QueryDict(url.query, mutable=True)
            params["external"] = provider
            search_url = url._replace(query=params.urlencode()).geturl()
    ordered = wants_streamed_page(request, search_url)
    base_queryset = snapshot_view_scope(request, search_url, model_admin=model_admin, ordered=ordered)
    cache_key = get_public_search_cache_key if public else get_admin_search_cache_key

    return snapshot_search_stream_response(
        query,
        base_queryset,
        search_mode=search_mode,
        config=config,
        cache_key=cache_key(request, search_url),
        thread_name="public-snapshot-search-stream" if public else "admin-snapshot-search-stream",
        public=public,
        allow_search_fallback=not public and request.user.is_authenticated and request.user.is_staff,
        list_request=(request, search_url),
        ordered_page=ordered,
        report_work=request.headers.get("X-ArchiveBox-Search-Progress"),
    )
