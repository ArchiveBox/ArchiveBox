__package__ = "archivebox.search"

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from copy import copy
from functools import partial
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import connections
from django.db.models import Case, CharField, Q, Value, When
from django.db.models.functions import Cast
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, QueryDict, StreamingHttpResponse

from django_search_backends import iter_filtered_search_result_ids
from django_search_stream import SearchCount, SearchPreview, render_search_fragment, search_stream_response, search_worker
from django_search_stream import search_state as get_search_state

from archivebox.search.progress import SearchProgress
from archivebox.search.config import get_search_mode, get_search_mode_base
from archivebox.misc.util import equivalent_urls
from django_queryset_pagination.paginators import sql_predicate_cost
from django_queryset_pagination.prefetch import iter_ranked_ids
from archivebox.search.language import owner_predicate, url_prefix_upper_bound
from archivebox.search.query import (
    MAX_SEARCH_RANK_IDS,
    IncompleteSearch,
    crawl_config_values_search_wave,
    iter_query_search_ids,
    url_search_q,
)


search_state = partial(get_search_state, cache_alias="search_results", generation_header="X-ArchiveBox-Search-Generation")


def sql_page_key(request, url, token):
    # A page belongs to one search, user, sort, and submission. Never put its
    # bounded IDs in the membership cache shared by exports or other pages.
    target = urlsplit(url)
    scope = sorted(QueryDict(target.query).lists())
    payload = json.dumps([str(request.user.pk), target.path, scope, token])
    return "abx:sql-page:" + hashlib.sha256(payload.encode()).hexdigest()


def streamed_page_ids(request):
    if preview := getattr(request, "_archivebox_search_preview", None):
        return [preview]
    token = request.headers.get("X-ArchiveBox-Search-Page")
    if token and len(token) == 32:
        state = search_state(request, sql_page_key(request, request.get_full_path(), token))
        if state is not None:
            return [UUID(pk) for pk in state["ids"]]
    return None


def get_admin_search_cache_key(request, url: str | None = None) -> str:
    """Keep the same authorized membership across Library layouts and sorts."""
    from django.urls import reverse
    from archivebox.core.exports import SIDEBAR_LABEL_PARAMS

    target = urlsplit(url or request.get_full_path())
    params = QueryDict(target.query, mutable=True)
    for key in ("o", "p", "sidebar", "sidebar_sort", *SIDEBAR_LABEL_PARAMS):
        params.pop(key, None)
    # Preserve each key's value order: repeated values may be meaningful to
    # filters. Sorting keys only makes equivalent URL parameter order stable.
    if params.get("search_mode") == "query":
        params.pop("search_mode")
    payload = json.dumps(
        {
            "user": str(request.user.pk or "anon"),
            "path": reverse("admin:core_snapshot_changelist") if target.path == reverse("admin:grid") else target.path,
            "params": sorted((key, params.getlist(key)) for key in params),
            "mode": get_search_mode(params.get("search_mode") or "query", config=request.archivebox_config),
        },
        sort_keys=True,
    )
    return f"abx:admin-search:{hashlib.sha256(payload.encode()).hexdigest()}"


def get_public_search_cache_key(request, url: str | None = None) -> str:
    """Keep streamed IDs, counts and pagination local to the viewer."""
    viewer = request.user.pk if request.user.is_active else None
    target = urlsplit(url or request.get_full_path())
    params = QueryDict(target.query, mutable=True)
    for key in ("page", "sidebar"):
        params.pop(key, None)
    if params.get("search_mode") == "query":
        params.pop("search_mode")
    payload = json.dumps(
        {
            "viewer": viewer,
            "path": target.path,
            "params": sorted((key, params.getlist(key)) for key in params),
            "mode": get_search_mode(params.get("search_mode") or "query", config=request.archivebox_config),
        },
        sort_keys=True,
    )
    return f"abx:public-search:{hashlib.sha256(payload.encode()).hexdigest()}"


def get_cached_admin_search_state(request):
    """Read one membership cache once for consistent IDs and completion state."""
    cached = search_state(request, get_admin_search_cache_key(request))
    return cached if isinstance(cached, dict) else None


def get_cached_admin_search_ids(request) -> list[str] | None:
    """Return streamed admin search IDs from Django cache."""
    cached = get_cached_admin_search_state(request)
    return (cached.get("ids") or []) if cached is not None else None


def get_cached_public_search_ids(request) -> list[str] | None:
    """Return streamed public search IDs from Django cache."""
    cached = get_cached_public_search_state(request)
    if isinstance(cached, dict):
        return cached.get("ids") or []
    return None


def get_cached_public_search_state(request) -> dict | None:
    """Return streamed public search state from Django cache."""
    cached = search_state(request, get_public_search_cache_key(request))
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


def iter_meta_search_ids(query, queryset, *, limit=None, stop_event=None, public=False):
    """Yield the same URL, scalar and JSON ranks as the settled Meta page."""
    waves = ((queryset, wave) for wave in metadata_waves(query, queryset, prefixes=True, public=public))
    yield from iter_ranked_ids(waves, ("url", "pk"), limit=limit, stop_event=stop_event, parallel=True)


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


def normalize_search_result_id(snapshot_id) -> str | None:
    """Return a compact Snapshot ID string from a search provider result."""
    if isinstance(snapshot_id, UUID):
        return snapshot_id.hex
    snapshot_id = str(snapshot_id).strip().lower().replace("-", "")
    if len(snapshot_id) != 32 or any(char not in "0123456789abcdef" for char in snapshot_id):
        return None
    return snapshot_id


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
        provider = iter_meta_search_ids(query, base_queryset)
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
            yield from map(normalize_search_result_id, provider)
        elif search_mode_base == "url":
            seen = set()
            for pk in provider:
                snapshot_id = normalize_search_result_id(pk)
                if snapshot_id and snapshot_id not in seen:
                    seen.add(snapshot_id)
                    yield snapshot_id
        else:
            yield from iter_filtered_search_result_ids(
                provider, base_queryset, normalize=normalize_search_result_id, batch_size=MAX_SEARCH_RANK_IDS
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
    external = bool(not public and list_request and QueryDict(urlsplit(list_request[1]).query).get("external"))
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
            ranked=not base_queryset.query.order_by
            if not ordered_page or not list_request
            else "o" not in QueryDict(urlsplit(list_request[1]).query),
        )
        if page_query is None:
            ranked_query = search.sql_queryset(ranked=True, settled=True)
    elif local_page and search_mode == "meta":
        ranked_query = metadata_queryset(
            base_queryset,
            query,
            public=public,
            ranked=not list_request or "o" not in QueryDict(urlsplit(list_request[1]).query),
        )
    elif search_mode == "url":
        page_query = base_queryset.filter(url_search_q(query.strip()))

    if page_query is not None:
        if not ordered_page or not list_request:
            return HttpResponse(status=204)
        request, list_url = list_request
        page_token = uuid4().hex
        cache_key = sql_page_key(request, list_url, page_token)
    elif ranked_query is None and (search is not None or ordered_page):
        # Membership is shared across column sorts. The changelist orders the
        # entire confirmed queryset, including hits found after the first page.
        base_queryset = base_queryset.order_by()
        if search is not None:
            search.scope = base_queryset

    generation = uuid4().hex

    stream_fragments = bool(list_request and list_request[0].headers.get("X-ArchiveBox-Search-Fragments") == "1")
    preview_only = bool(ordered_page and list_request and list_request[0].headers.get("X-ArchiveBox-Search-First-Row") == "1")
    requested_sort = bool(list_request and "o" in QueryDict(urlsplit(list_request[1]).query))
    page_size = config.SNAPSHOTS_PER_PAGE
    # A bookmarked remote-only page must know the remote count before
    # Django validates its number, even when local search state expired.
    numbered = bool(list_request and "p" in QueryDict(urlsplit(list_request[1]).query))

    def render_fragment(phase, cursor, ids=(), *, done=False, indexed_match=None, external=()):
        # Use the normal list renderer for these same authorized results.
        # A second HTTP request would compete with this stream's own slot.
        from django.urls import reverse

        assert list_request is not None
        request, list_url = list_request
        allowed = (reverse("public-index"),) if public else (reverse("admin:core_snapshot_changelist"), reverse("admin:grid"))
        fragment = copy(request)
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
        if page_query is not None:
            from django_queryset_pagination.paginators import iter_queryset_page

            if stream_fragments and search and search.indexed_evidence:
                # The index can prove a match before we know its final
                # position. Keep that preview out of the ordered page,
                # its cache, and the pagination cursor's result count.
                search.stop_event = stop_event
                quick, _ = search.indexed_bounds
                if isinstance(quick, Q) and quick != search.complete_sql_predicate:
                    if match := next(search.indexed_witnesses(quick), None):
                        yield SearchPreview(match)
            iterator = iter_queryset_page(
                page_query.values_list("pk", flat=True),
                base_queryset=base_queryset.model.objects.using(base_queryset.db).values_list("pk", flat=True),
                start=0,
                size=config.SNAPSHOTS_PER_PAGE + 1,
                chunk_size=1,
            )
        elif ranked_query is not None:
            if requested_sort:
                # An explicit column order can promote a late match.
                # Only the ordered query can certify its first row.
                iterator = ranked_query.values_list("pk", flat=True)[: page_size + 1].iterator(chunk_size=1)
            elif search is None:
                iterator = iter_meta_search_ids(query, base_queryset, limit=page_size + 1, stop_event=stop_event, public=public)
            else:
                waves = (*search.sql_priorities, (base_queryset, search.complete_sql_predicate))
                iterator = iter_ranked_ids(
                    waves,
                    search.sql_ordering,
                    limit=page_size + 1,
                    stop_event=stop_event,
                    parallel=bool(sql_predicate_cost(search.complete_sql_predicate)[0]),
                )
        elif search is not None:
            search.stop_event = stop_event
            iterator = search.stream()
        else:
            iterator = iter_search_result_ids(
                query,
                base_queryset,
                search_mode=search_mode,
                config=config,
                stop_event=stop_event,
                progress=progress,
            )
        if progress and (page_query is not None or ranked_query is not None):
            iterator = progress.reading(iterator, "sql")
        remaining = page_size + 1
        try:
            for snapshot_id in iterator:
                if stop_event.is_set():
                    return
                if pk := normalize_search_result_id(snapshot_id):
                    yield pk
                    if ranked_query is not None:
                        remaining -= 1
                        if not remaining:
                            # A lookahead proves Next, but numeric clients require the actual total.
                            if not stream_fragments and not stop_event.is_set():
                                yield SearchCount(ranked_query.order_by().values("pk").count())
                            return
            if search and search.partial:
                raise IncompleteSearch
        finally:
            if close := getattr(iterator, "close", None):
                close()

    if external and list_request:

        def produce(stop_event, emit):
            from archivebox.search.backends import iter_external_snapshots

            for row in iter_external_snapshots(*list_request, stop_event=stop_event):
                if stop_event.is_set():
                    break
                emit(row)

        async def records():
            count = 0
            with search_worker(produce, using=None, progress=progress, thread_name=thread_name) as next_batch:
                yield "0" + " " * 4096 + "\n"
                while True:
                    batch = await asyncio.to_thread(next_batch, 1 if not count else 8)
                    done = bool(batch and batch[-1] is None)
                    if done:
                        batch.pop()
                    for item in batch:
                        if isinstance(item, BaseException):
                            raise item
                    if done or batch:
                        fragment = await asyncio.to_thread(render_fragment, "rows", count, external=batch)
                        if not fragment:
                            yield "error Could not load snapshot results\n"
                            return
                        count += len(batch)
                        yield "rows " + json.dumps({"count": count, "done": done, **fragment}) + "\n"
                    if done:
                        return

        response = StreamingHttpResponse(records(), content_type="text/plain")
        response["Cache-Control"] = "private, no-store"
        response["X-ArchiveBox-Search-Generation"] = generation
        response["X-Accel-Buffering"] = "no"
        setattr(response, "_archivebox_defer_stream_end", True)
        return response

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
    )
    setattr(response, "_archivebox_defer_stream_end", True)
    if stream_fragments and not public and list_request and not numbered:
        from archivebox.search.backends import external_snapshots

        local_rows = response.streaming_content
        assert isinstance(local_rows, AsyncIterator)

        async def combined():
            count = 0
            async for line in local_rows:
                yield line
                if line[:1].isdigit():
                    count = int(line)
                if line.startswith(b"error "):
                    return
            extra = await asyncio.to_thread(external_snapshots, *list_request)
            if extra:
                fragment = await asyncio.to_thread(render_fragment, "rows", "start", external=extra)
                if fragment:
                    yield "rows " + json.dumps({"count": count, "done": True, **fragment}) + "\n"

        response.streaming_content = combined()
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
        from archivebox.search.backends import external_query, external_search_providers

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
