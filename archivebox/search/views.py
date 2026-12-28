__package__ = "archivebox.search"

import asyncio
import hashlib
import json
import threading
import time
from contextlib import ExitStack
from contextvars import copy_context
from copy import copy
from itertools import batched
from queue import Empty, Full, Queue
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connections
from django.db.models import Case, CharField, Q, Value, When
from django.db.models.functions import Cast
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, QueryDict, StreamingHttpResponse

from archivebox.search.progress import SearchProgress
from archivebox.search.config import get_search_mode, get_search_mode_base
from archivebox.misc.util import equivalent_urls
from archivebox.search.language import owner_predicate, sql_predicate_cost, url_prefix_upper_bound
from archivebox.search.query import (
    MAX_SEARCH_RANK_IDS,
    IncompleteSearch,
    crawl_config_values_search_wave,
    iter_query_search_ids,
    url_search_q,
)


SEARCH_RESULT_CACHE_TTL = 60


def search_state(request, key):
    cache = caches["search_results"]
    generation = request.headers.get("X-ArchiveBox-Search-Generation") or cache.get(key)
    if not isinstance(generation, str) or len(generation) != 32 or not all(c in "0123456789abcdef" for c in generation):
        return None
    return cache.get(f"{key}:{generation}")


def ranked_page_ids(scope, ids, *, start, size):
    """Keep provider order and recheck current visibility without sorting the whole cache in SQL."""
    page = []
    for batch in batched(ids, min(512, max(16, size))):
        valid = {pk.hex: pk for pk in scope.filter(pk__in=batch).order_by().values_list("pk", flat=True)}
        for snapshot_id in batch:
            if snapshot_id not in valid:
                continue
            if start:
                start -= 1
                continue
            page.append(valid[snapshot_id])
            if len(page) == size:
                return page
    return page


def search_row_cursor(rows, previous):
    """Acknowledge an ordered page prefix without storing browser state on the server."""
    # Validate against current, permission-filtered rows. A new sort, removed
    # permission or changed prefix gets an authoritative replacement page.
    # A long-running disk scan can resume even after a server cache expires.
    digest = hashlib.sha256()
    retained = 0
    length = 0
    head, _, signature = previous.partition(".")
    for length, row in enumerate(rows, 1):
        digest.update(row.pk.bytes)
        if str(length) == head and digest.hexdigest() == signature:
            retained = length
    return retained, f"{length}.{digest.hexdigest()}"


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


def iter_ranked_ids(waves, ordering, *, limit=None, stop_event=None, parallel=False):
    # ORDER BY CASE must evaluate every rank before returning even one ID.
    # Each wave can overlap every preceding row, so each needs at most the
    # same page and lookahead. No collection-sized ID list crosses into Python.
    waves = tuple(waves)

    def rows(wave):
        scope, predicate = wave
        return scope.filter(predicate).order_by(*ordering).values_list("pk", flat=True)[:limit]

    def matches():
        from archivebox.search.interpreter import prefetch_sql

        # A new connection has a cold SQLite page cache. Overlap independent
        # scalar and JSON scans only after the indexed seeks fall short. A
        # separate reader cannot see the caller's uncommitted rows.
        scope, _ = waves[-1]
        if not parallel or not limit or len(waves) < 2 or connections[scope.db].in_atomic_block:
            for wave in waves:
                yield from rows(wave).iterator(chunk_size=1)
            return
        for wave in waves[:-2]:
            yield from rows(wave).iterator(chunk_size=1)
        ready = threading.Event()
        with prefetch_sql(rows(waves[-1]), stop_event, ready) as read:
            yield from rows(waves[-2]).iterator(chunk_size=1)
            while True:
                ready.clear()
                batch = read()
                if batch is None:
                    return
                if batch:
                    yield from batch
                else:
                    ready.wait()

    seen = set()
    for pk in matches():
        if pk not in seen:
            seen.add(pk)
            yield pk
            if len(seen) == limit:
                return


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


def normalize_search_result_id(snapshot_id) -> str | None:
    """Return a compact Snapshot ID string from a search provider result."""
    if isinstance(snapshot_id, UUID):
        return snapshot_id.hex
    snapshot_id = str(snapshot_id).strip().lower().replace("-", "")
    if len(snapshot_id) != 32 or any(char not in "0123456789abcdef" for char in snapshot_id):
        return None
    return snapshot_id


def iter_filtered_search_result_ids(iterator, queryset, *, flush_max_delay=0.05):
    """Yield provider IDs that still match the filtered queryset.

    Search backends can discover IDs outside the current list scope. Flush by
    elapsed time so sparse providers do not wait for a fixed batch size.
    """
    batch = []
    seen = set()
    queued = set()
    last_flush_at = 0.0

    def flush_batch():
        nonlocal batch, queued, last_flush_at
        if not batch:
            return
        batch_ids = batch
        batch = []
        queued = set()
        last_flush_at = time.monotonic()
        valid = {pk.hex for pk in queryset.filter(pk__in=batch_ids).order_by().values_list("pk", flat=True)}
        for snapshot_id in batch_ids:
            if snapshot_id in valid and snapshot_id not in seen:
                seen.add(snapshot_id)
                yield snapshot_id

    for snapshot_id in iterator:
        snapshot_id = normalize_search_result_id(snapshot_id)
        if not snapshot_id or snapshot_id in seen or snapshot_id in queued:
            continue
        batch.append(snapshot_id)
        queued.add(snapshot_id)
        if not seen or len(batch) >= MAX_SEARCH_RANK_IDS or time.monotonic() - last_flush_at >= flush_max_delay:
            yield from flush_batch()
    if batch:
        yield from flush_batch()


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
            yield from iter_filtered_search_result_ids(provider, base_queryset)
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
    if not query:
        return StreamingHttpResponse((), content_type="text/plain")

    progress = SearchProgress() if report_work == "2" else None
    search = None
    page_query = None
    ranked_query = None
    page_token = None
    if search_mode == "query":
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
    elif search_mode == "meta":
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

    def render_fragment(phase, cursor, sql_page=None, indexed_match=None):
        # Use the normal list renderer for these same authorized results.
        # A second HTTP request would compete with this stream's own slot.
        from django.urls import resolve, reverse

        assert list_request is not None
        request, list_url = list_request
        target = urlsplit(list_url)
        allowed = (reverse("public-index"),) if public else (reverse("admin:core_snapshot_changelist"), reverse("admin:grid"))
        if target.path not in allowed:
            return None
        fragment = copy(request)
        fragment._archivebox_search_preview = indexed_match
        if sql_page is not None:
            # Only this in-process render shares the producer's page.
            # Subsequent navigation (including other sorts) reruns live SQL.
            fragment._archivebox_sql_page = sql_page
        fragment.path = fragment.path_info = target.path
        fragment.GET = QueryDict(target.query)
        fragment.META = {
            **request.META,
            "QUERY_STRING": target.query,
            "PATH_INFO": target.path,
            "HTTP_X_REQUESTED_WITH": "XMLHttpRequest",
            "HTTP_X_ARCHIVEBOX_SEARCH_GENERATION": generation,
            "HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT": phase,
            "HTTP_X_ARCHIVEBOX_SEARCH_ROWS": cursor,
            "HTTP_X_ARCHIVEBOX_SEARCH_PAGE": page_token or "",
        }
        fragment.__dict__.pop("headers", None)
        fragment.resolver_match = resolve(target.path)
        try:
            if not public and stream_fragments:
                from django.contrib.auth.middleware import AuthenticationMiddleware
                from django.contrib.sessions.middleware import SessionMiddleware

                # A later fragment must see the same current session and
                # permissions as publishing it via a new list request.
                fragment.__dict__.pop("_cached_user", None)
                fragment.__dict__.pop("_acached_user", None)
                SessionMiddleware(lambda request: HttpResponse()).process_request(fragment)
                AuthenticationMiddleware(lambda request: HttpResponse()).process_request(fragment)
            response = fragment.resolver_match.func(fragment)
            if response.status_code != 200 or not hasattr(response, "render"):
                return None
            response.render()
            return {
                "html": response.content.decode(response.charset),
                "headers": {k: v for k, v in response.items() if k.startswith("X-ArchiveBox-Search-")},
            }
        finally:
            close_old_connections()

    async def snapshot_ids():
        seen = set()
        ids = []
        total = None
        last_sent = 0
        last_sent_at = time.monotonic()
        stream_max_delay = 0.05
        stream_padding = " " * 4096
        queue = Queue(maxsize=256)
        stop_event = threading.Event()
        cache = caches["search_results"]
        state_key = f"{cache_key}:{generation}"
        last_cached_at = time.monotonic()
        cached_generation = None

        scan_partial = False

        def cache_results(done):
            nonlocal last_cached_at, cached_generation
            partial = bool(scan_partial or (search and search.partial))
            state = {"ids": ids, "done": done, "partial": partial}
            if total is not None:
                state["count"] = total
            cache.set(state_key, state, SEARCH_RESULT_CACHE_TTL)
            cached_generation = len(ids), done, partial
            last_cached_at = time.monotonic()

        await asyncio.to_thread(cache_results, False)
        # Sorts and exports resolve the latest submission by scope. Each stream
        # updates only its own generation, even when another tab repeats it.
        await cache.aset(cache_key, generation, timeout=None)

        def emit(item):
            while not stop_event.is_set():
                try:
                    queue.put(item, timeout=0.1)
                    return
                except Full:
                    continue

        def next_batch(limit):
            # A producer may find several rows then block on remote storage.
            # Flush on the consumer clock even when no next match arrives.
            batch = []
            try:
                batch.append(queue.get(timeout=stream_max_delay))
                while len(batch) < limit:
                    batch.append(queue.get_nowait())
            except Empty:
                pass
            return batch

        def run_search():
            with ExitStack() as stack:
                if progress:
                    stack.enter_context(progress.phase("matching"))
                    stack.enter_context(connections[base_queryset.db].execute_wrapper(progress.sql))
                produce()

        def produce():
            nonlocal scan_partial
            iterator = None
            db = raw_sqlite = None
            try:
                close_old_connections()
                db = connections[base_queryset.db]
                if db.vendor == "sqlite":
                    # A replaced search may still be inside one long SQL scan
                    # with no rows to yield. Stop that worker's own statement
                    # as soon as the HTTP stream disconnects.
                    db.ensure_connection()
                    raw_sqlite = db.connection
                    raw_sqlite.set_progress_handler(stop_event.is_set, 10_000)
                if ranked_query is not None and stream_fragments and not ordered_page:
                    # The bookmarked page uses its own SQL slice and requests
                    # a footer only if that slice includes a lookahead.
                    return
                if page_query is not None:
                    from archivebox.misc.paginators import iter_snapshot_page

                    if stream_fragments and search and search.indexed_evidence:
                        # The index can prove a match before we know its final
                        # position. Keep that preview out of the ordered page,
                        # its cache, and the pagination cursor's result count.
                        search.stop_event = stop_event
                        quick, _ = search.indexed_bounds
                        if isinstance(quick, Q) and quick != search.complete_sql_predicate:
                            if match := next(search.indexed_witnesses(quick), None):
                                emit(match)
                    iterator = iter_snapshot_page(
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
                for snapshot_id in iterator:
                    if stop_event.is_set():
                        break
                    snapshot_id = normalize_search_result_id(snapshot_id)
                    if not snapshot_id or snapshot_id in seen:
                        continue
                    seen.add(snapshot_id)
                    if progress and progress.first_result_trace is not None and len(seen) == 1:
                        progress.mark_first_result("scoped_id_queued")
                    emit(snapshot_id)
                    if ranked_query is not None and len(seen) == page_size + 1:
                        # Browser totals are optional and budgeted by the footer.
                        # Numeric clients explicitly request an exact result count.
                        # Preserve their contract and the worker's cancellation handler.
                        if not stream_fragments and not stop_event.is_set():
                            emit(ranked_query.order_by().values("pk").count())
                        break
            except IncompleteSearch:
                # The preview remains useful, but its IDs must never become
                # authoritative for a later select-across POST.
                scan_partial = True
            except BaseException as err:
                emit(err)
            finally:
                if iterator is not None:
                    try:
                        iterator.close()
                    except AttributeError:
                        pass
                if raw_sqlite is not None and db is not None and db.connection is raw_sqlite:
                    raw_sqlite.set_progress_handler(None, 0)
                close_old_connections()
                emit(None)

        fragment_count = fragment_at = 0
        cursor = "start"
        page_filled = False
        try:
            # Preserve the streaming request's context through SQL and filesystem
            # search, so its work stays attached to the requesting user and trace.
            threading.Thread(target=copy_context().run, args=(run_search,), name=thread_name, daemon=True).start()
            yield f"0{stream_padding}\n"
            heartbeat = time.monotonic()
            last_work, work_sent_at = None, 0
            while True:
                done = False
                indexed_match = None
                # Publish the first row on its own before batching the rest,
                # even when a fast producer already filled the queue.
                for item in await asyncio.to_thread(next_batch, 1 if not last_sent else queue.maxsize):
                    if isinstance(item, BaseException):
                        raise item
                    if item is None:
                        done = True
                    elif isinstance(item, UUID):
                        indexed_match = item
                    elif isinstance(item, int):
                        total = item
                    else:
                        if progress and progress.first_result_trace is not None and not ids:
                            progress.mark_first_result("scoped_id_dequeued")
                        ids.append(item)
                now = time.monotonic()
                if now - last_cached_at >= SEARCH_RESULT_CACHE_TTL / 2:
                    await asyncio.to_thread(cache_results, False)
                needs_preview = fragment_due = False
                if stream_fragments:
                    added = len(ids) - fragment_count
                    needs_preview = not fragment_at and bool(ids or indexed_match) and not done
                    page_ready = bool(ids) and fragment_count < page_size + 1 <= len(ids)
                    revised_sort_page = not requested_sort or fragment_count < page_size or added >= page_size
                    needs_rows = not page_filled and bool(added) and revised_sort_page and (page_ready or now - fragment_at >= 0.3)
                    needs_final = done and (not page_token or not fragment_count or bool(added))
                    fragment_due = needs_preview or needs_rows or needs_final
                if fragment_due or done or (len(ids) != last_sent and (not last_sent or now - last_sent_at >= stream_max_delay)):
                    if cached_generation != (len(ids), done, bool(scan_partial or (search and search.partial))):
                        await asyncio.to_thread(cache_results, done)
                    first_count = not last_sent and bool(ids)
                    count_line = None
                    count = total if total is not None else len(ids)
                    if count != last_sent:
                        last_sent, last_sent_at = count, now
                        count_line = f"{last_sent}{stream_padding}\n"
                    if stream_fragments and count_line is not None:
                        if progress and progress.first_result_trace is not None and first_count:
                            progress.mark_first_result("first_count")
                        yield count_line
                    if fragment_due:
                        if done:
                            # Verification is complete, but the final page still
                            # needs to render and reach the browser.
                            yield 'work {"phase":"rendering"}\n'
                        preview = needs_preview
                        # A full page plus one extra ID proves Next, never a total.
                        sql_page = ids if done and ordered_page and ranked_query is not None else None
                        if fragment := await asyncio.to_thread(
                            render_fragment,
                            "preview" if preview else "rows",
                            cursor,
                            sql_page,
                            indexed_match,
                        ):
                            cursor = fragment["headers"].get("X-ArchiveBox-Search-Rows", "start")
                            page_filled = "X-ArchiveBox-Search-Page-Filled" in fragment["headers"]
                            if progress and progress.first_result_trace is not None and not fragment_at:
                                progress.mark_first_result("first_html")
                            fragment_count, fragment_at = len(ids), time.monotonic()
                            kind = "first" if preview else "rows"
                            yield (
                                kind
                                + " "
                                + json.dumps(
                                    {"count": 1 if indexed_match else count, "done": done, **fragment},
                                    ensure_ascii=False,
                                    separators=(",", ":"),
                                )
                                + "\n"
                            )
                        else:
                            yield "error Could not load snapshot results\n"
                            return
                    elif preview_only and not stream_fragments and first_count:
                        if fragment := await asyncio.to_thread(render_fragment, "preview", "start"):
                            yield "first " + json.dumps({"count": len(ids), **fragment}) + "\n"
                    if not stream_fragments and count_line is not None:
                        yield count_line
                # File workers already know their current batch. Opt in on this
                # stream so older clients still receive only numeric match counts.
                if report_work == "1" and search and not done and now - work_sent_at >= 0.5:
                    work = search.archive_batch
                    if work[1] and work != last_work:
                        yield f"batch {work[0]} {work[1]}\n"
                        last_work, work_sent_at = work, now
                # The browser advances the clock locally. Piggyback state changes
                # on the existing half-second cadence, and use the normal
                # heartbeat to resync idle timers even when no new row matches.
                if progress and not done and now - work_sent_at >= 0.5:
                    work_sent_at = now
                    key, sample = progress.sample()
                    if key != last_work or now - heartbeat >= 10:
                        yield "work " + json.dumps(sample, separators=(",", ":")) + "\n"
                        last_work, heartbeat = key, now
                if done:
                    break
                if now - heartbeat >= 10:
                    heartbeat = now
                    yield "\n"
        finally:
            stop_event.set()
            if progress:
                progress.print_first_result_trace()

    response = StreamingHttpResponse(snapshot_ids(), content_type="text/plain")
    setattr(response, "_archivebox_defer_stream_end", True)
    response["X-ArchiveBox-Search-Generation"] = generation
    if page_token:
        response["X-ArchiveBox-Search-Page"] = page_token
    response["X-Accel-Buffering"] = "no"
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


def admin_snapshot_search_stream_view(model_admin, request):
    """Stream admin Snapshot search progress and cache matching IDs."""
    query = (request.GET.get("q") or "").strip()
    config = request.archivebox_config
    search_mode = get_search_mode(request.GET.get("search_mode") or "query", config=config)

    search_url = request.GET.get("search_url") or request.get_full_path()
    if not stream_target_matches(request, search_url, query, search_mode):
        return HttpResponseBadRequest("Search expression and result URL disagree.", content_type="text/plain")
    ordered = wants_streamed_page(request, search_url)
    base_queryset = snapshot_view_scope(request, search_url, model_admin=model_admin, ordered=ordered)

    return snapshot_search_stream_response(
        query,
        base_queryset,
        search_mode=search_mode,
        config=config,
        cache_key=get_admin_search_cache_key(request, search_url),
        thread_name="admin-snapshot-search-stream",
        allow_search_fallback=request.user.is_authenticated and request.user.is_staff,
        list_request=(request, search_url),
        ordered_page=ordered,
        report_work=request.headers.get("X-ArchiveBox-Search-Progress"),
    )


def public_snapshot_search_stream_view(request):
    """Stream public Snapshot search progress and cache matching IDs."""
    from archivebox.config.common import get_request_config

    config = getattr(request, "archivebox_config", None) or get_request_config(request, resolve_plugins=False)
    if not request.user.is_authenticated and not config.PUBLIC_INDEX:
        return HttpResponseForbidden("Public index is disabled")

    query = (request.GET.get("q") or "").strip()
    search_mode = get_search_mode(request.GET.get("search_mode") or "query", config=config)
    search_url = request.GET.get("search_url") or request.get_full_path()
    if not stream_target_matches(request, search_url, query, search_mode):
        return HttpResponseBadRequest("Search expression and result URL disagree.", content_type="text/plain")
    ordered = wants_streamed_page(request, search_url)
    base_queryset = snapshot_view_scope(request, search_url, ordered=ordered)

    return snapshot_search_stream_response(
        query,
        base_queryset,
        search_mode=search_mode,
        config=config,
        cache_key=get_public_search_cache_key(request, search_url),
        thread_name="public-snapshot-search-stream",
        public=True,
        list_request=(request, search_url),
        ordered_page=ordered,
        report_work=request.headers.get("X-ArchiveBox-Search-Progress"),
    )
