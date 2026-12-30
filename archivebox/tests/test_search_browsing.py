from archivebox.tests import require
import asyncio
import threading
from urllib.parse import urlencode
import pytest
from asgiref.sync import async_to_sync
from django.core.cache import caches
from django.db.backends.signals import connection_created
from archivebox.core.models import Snapshot, Folder
from archivebox.search.views import get_admin_search_cache_key, search_state
from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def isolate_search_result_cache(settings, tmp_path):
    # xdist gives each test its own collection, but Django configures this
    # file cache at import time. Keep generations from different DBs apart.
    settings.CACHES = {
        **settings.CACHES,
        "search_results": {**settings.CACHES["search_results"], "LOCATION": tmp_path / "search-results"},
    }


def complete_search(client, params):
    path = "/admin/core/snapshot/"
    response = client.get(path + "search-stream/", {**params, "search_url": path + "?" + urlencode(params)}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200

    async def consume():
        return b"".join([chunk async for chunk in response.streaming_content])

    async_to_sync(consume)()
    return path


def test_next_page_uses_confirmed_rows_while_search_is_running(admin_client, crawl):
    Snapshot.objects.bulk_create(
        Snapshot(crawl=crawl, url=f"https://en.wikipedia.org/wiki/Topic_{i}", timestamp=str(1900000000 + i)) for i in range(650)
    )
    path = "/admin/core/snapshot/"
    # A mixed file/metadata search still publishes incremental matches.
    # Pure metadata now reads a single page and one SQL count.
    params = {"q": "meta:wikipedia OR linksto:wikipedia", "search_mode": "query"}
    search_url = path + "?" + urlencode(params)
    response = admin_client.get(path + "search-stream/", {**params, "search_url": search_url}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    key = get_admin_search_cache_key(response.wsgi_request, search_url)

    async def visit_next_page():
        stream = response._iterator
        try:
            while int(await anext(stream)) < 101:
                # A reader may consume updates more slowly than the 50ms
                # progress cadence. The bounded producer keeps working.
                await asyncio.sleep(0.06)
            state = await asyncio.to_thread(search_state, response.wsgi_request, key)
            assert state is not None
            assert not state["done"]
            second = await asyncio.to_thread(admin_client.get, path, {**params, "p": "2"}, HTTP_HOST=ADMIN_TEST_HOST)
            assert second.status_code == 200
            cl = second.context["cl"]
            assert cl.page_num == 2 and not cl.search_stream_complete
            assert [row.pk.hex for row in cl.result_list] == state["ids"][50:100]
            assert [int(update) async for update in stream][-1] == 650
        finally:
            await stream.aclose()

    async_to_sync(visit_next_page)()


@pytest.mark.parametrize("aborted", [True, False], ids=["stale-final", "stale-progress"])
def test_superseded_meta_search_cannot_overwrite_replacement(admin_client, crawl, aborted):
    query = "example.org"
    snapshots = [
        Snapshot.objects.create(crawl=crawl, url=url, timestamp=str(1900000000 + i))
        for i, url in enumerate((f"https://{query}/capture", f"https://www.{query}/capture", f"http://{query}/capture"))
    ]
    path = "/admin/core/snapshot/"
    params = {"q": query, "search_mode": "meta"}
    search_url = path + "?" + urlencode(params)
    requests = {**params, "search_url": search_url}
    old = admin_client.get(path + "search-stream/", requests, HTTP_HOST=ADMIN_TEST_HOST)
    replacement = admin_client.get(path + "search-stream/", requests, HTTP_HOST=ADMIN_TEST_HOST)
    assert old.status_code == replacement.status_code == 200
    key = get_admin_search_cache_key(old.wsgi_request, search_url)
    stalled_worker = None
    stalled = threading.Event()
    release = threading.Event()
    stalled_after_progress = threading.Event()
    release_after_progress = threading.Event()

    def hold_next_real_prefix(execute, sql, params, many, context):
        nonlocal stalled_worker
        if params and params[0] == f"https://www.{query}/" and not stalled.is_set():
            stalled_worker = threading.current_thread()
            stalled.set()
            assert release.wait(10), "Old search producer not released"
        if not aborted and threading.current_thread() is stalled_worker and params and params[0] == f"http://{query}/":
            stalled_after_progress.set()
            assert release_after_progress.wait(10), "Old search producer not released after progress"
        return execute(sql, params, many, context)

    def observe_connection(sender, connection, **kwargs):
        if threading.current_thread().name == "admin-snapshot-search-stream":
            connection.execute_wrappers.append(hold_next_real_prefix)

    async def overlap():
        iterator = old._iterator
        try:
            assert int(await asyncio.wait_for(anext(iterator), 5)) == 0
            assert int(await asyncio.wait_for(anext(iterator), 5)) == 1
            assert await asyncio.to_thread(stalled.wait, 5)
            assert search_state(old.wsgi_request, key) == {"ids": [snapshots[0].pk.hex], "done": False, "partial": False}

            async def consume_replacement():
                return [int(chunk) async for chunk in replacement.streaming_content]

            assert (await asyncio.wait_for(consume_replacement(), 5))[-1] == len(snapshots)
            expected = {"ids": [item.pk.hex for item in snapshots], "done": True, "partial": False}
            assert search_state(old.wsgi_request, key) == expected
            if aborted:
                await iterator.aclose()
            else:
                await asyncio.sleep(0.06)  # Permit a real progress publish after the 50 ms batching window.
            release.set()
            if not aborted:
                assert int(await asyncio.wait_for(anext(iterator), 5)) == 2
                assert await asyncio.to_thread(stalled_after_progress.wait, 5)
                assert search_state(old.wsgi_request, key) == expected
                await iterator.aclose()
                release_after_progress.set()
            assert stalled_worker is not None
            await asyncio.to_thread(stalled_worker.join, 5)
            assert not stalled_worker.is_alive()
            assert search_state(old.wsgi_request, key) == expected
        finally:
            release.set()
            release_after_progress.set()
            await iterator.aclose()
            if stalled_worker is not None:
                await asyncio.to_thread(stalled_worker.join, 5)

    connection_created.connect(observe_connection)
    try:
        async_to_sync(overlap)()
    finally:
        connection_created.disconnect(observe_connection)


@pytest.mark.parametrize("size", [60, 1200])
@pytest.mark.parametrize("mode", ["meta", "query"])
def test_completed_meta_search_sort_and_page_reuse(admin_client, crawl, size, mode):
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://www.amazon.com/{i:03}", title=f"Title {size - 1 - i:05}", timestamp=str(1900000000 + i), crawl=crawl)
            for i in range(size)
        ],
    )
    params = {"q": "amazon.com" if mode == "meta" else "meta:amazon.com OR linksto:amazon.com", "search_mode": mode}
    path = complete_search(admin_client, params)
    first = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.context["cl"].search_stream_complete
    assert len(first.context["cl"].result_list) == 50
    assert b"var initialForm =" not in first.content
    assert b'document.addEventListener("submit", streamSnapshotSearch)' in first.content
    second = admin_client.get(path, {**params, "p": "2"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert second.context["cl"].search_stream_complete
    assert len(second.context["cl"].result_list) == min(size - 50, 50)
    assert {s.pk for s in first.context["cl"].result_list}.isdisjoint(s.pk for s in second.context["cl"].result_list)
    assert set(first.context["cl"].queryset.values_list("pk", flat=True)) == {s.pk for s in snapshots}
    if size == 1200 and mode == "query":
        # Both membership and ordering must stay bounded on the full
        # select-across queryset, even outside the optimized page reader.
        _, bindings = first.context["cl"].queryset.values_list("pk", flat=True).query.sql_with_params()
        assert len(bindings) <= 2
    sorted_page = admin_client.get(path, {**params, "o": "4"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert sorted_page.context["cl"].search_stream_complete
    rows = list(sorted_page.context["cl"].queryset)
    assert [s.title for s in rows] == sorted(s.title for s in snapshots)
    assert rows[0].pk != first.context["cl"].result_list[0].pk
    for sidebar in ("tags", "domains"):
        switched = admin_client.get(path, {**params, "o": "4", "sidebar": sidebar}, HTTP_HOST=ADMIN_TEST_HOST)
        assert switched.status_code == 200
        assert switched.context["sidebar_mode"] == sidebar
        assert switched.context["cl"].search_stream_complete
        assert [row.pk for row in switched.context["cl"].result_list] == [row.pk for row in rows[:50]]
        assert b"var initialForm =" not in switched.content
    multi = admin_client.get(path, {**params, "o": "-4.5"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert multi.context["cl"].search_stream_complete
    assert [s.title for s in multi.context["cl"].result_list] == sorted((s.title for s in snapshots), reverse=True)[:50]
    back = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    assert [s.pk for s in back.context["cl"].result_list] == [s.pk for s in first.context["cl"].result_list]
    folder = Folder.objects.create(name="Different scope")
    scoped = admin_client.get(path, {**params, "folder": str(folder.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
    assert not scoped.context["cl"].search_stream_complete
    assert b"var initialForm =" in scoped.content
    key = get_admin_search_cache_key(first.wsgi_request)
    search_cache = caches["search_results"]
    generation = search_cache.get(key)
    assert search_cache.delete(f"{key}:{generation}")
    expired = admin_client.get(path, {**params, "p": "2"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert expired.status_code == 200
    assert not expired.context["cl"].search_stream_complete
    assert b"var initialForm =" in expired.content
    complete_search(admin_client, {**params, "p": "2"})
    resumed = admin_client.get(path, {**params, "p": "2"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert resumed.context["cl"].search_stream_complete
    assert len(resumed.context["cl"].result_list) == min(size - 50, 50)


def test_search_key_preserves_user_mode_and_multivalue_filters(admin_client, admin_user, django_user_model):
    live = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    request = live.wsgi_request

    def key(query):
        return get_admin_search_cache_key(request, "/admin/core/snapshot/?" + query)

    expected = key("q=amazon.com&search_mode=meta&tag=a&tag=b")
    assert expected == key("tag=a&tag=b&search_mode=meta&q=amazon.com&o=4&p=2&sidebar=domains")
    assert expected == key("tag=a&tag=b&search_mode=meta&q=amazon.com&tag_label=Books&sidebar_sort=name")
    assert expected != key("q=amazon.com&search_mode=meta&tag=a&tag=b&domain=amazon.com")
    assert expected != key("q=amazon.com&search_mode=meta&tag=b&tag=a")
    assert expected != key("q=amazon.com&search_mode=contents&tag=a&tag=b")
    assert expected != key("q=amazon.com&search_mode=meta&tag=a")
    other = django_user_model.objects.create_user(username="cache-other")
    request.user = other
    assert expected != key("q=amazon.com&search_mode=meta&tag=a&tag=b")


@pytest.mark.parametrize("sort", [None, "4"])
def test_cached_search_does_not_display_results_moved_out_of_folder(admin_client, crawl, sort):
    folder = Folder.objects.create(name="Search scope")
    other = Folder.objects.create(name="Outside search scope")
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://www.amazon.com/{i:03}",
                title=f"Title {59 - i:05}",
                timestamp=str(1900000000 + i),
                crawl=crawl,
                folder=folder,
            )
            for i in range(60)
        ],
    )
    params = {"q": "amazon.com", "search_mode": "meta", "folder": str(folder.pk)}
    path = complete_search(admin_client, params)
    expected = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    assert expected.context["cl"].search_stream_complete
    moved = expected.context["cl"].result_list[0]
    Snapshot.objects.filter(pk=moved.pk).update(folder=other)
    if sort is not None:
        params["o"] = sort
    response = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    changelist = response.context["cl"]
    assert changelist.search_stream_complete
    assert len(changelist.result_list) == 50
    assert moved.pk not in {row.pk for row in changelist.result_list}
    assert set(changelist.queryset.values_list("pk", flat=True)) == {row.pk for row in rows} - {moved.pk}
    if sort is not None:
        assert [row.title for row in changelist.result_list] == sorted(row.title for row in rows if row.pk != moved.pk)[:50]


@pytest.mark.parametrize("query", ["meta:Quasarpaper", "meta:Quasarpaper OR linksto:Quasarpaper"])
def test_settled_search_sorts_across_smart_folder_pages_and_views(admin_client, crawl, query):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import ArchiveResult, SnapshotTag, Tag

    folder = Folder.objects.create(name="Recent research", rules={"query": "permissions:public", "sort": "-output_size", "limit": 700})
    tag = Tag.objects.create(name="research")
    other = Tag.objects.create(name="papers")
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://news.ycombinator.com/item?id={i}",
                title=f"{'Quasarpaper' if i % 13 else 'Notes'} {i % 23:02}",
                timestamp=str(1901000000 + i),
                config={"PERMISSIONS": "public" if i % 17 else "private"},
                output_size=i,
                status="sealed" if i % 7 else "queued",
            )
            for i in range(820)
        ],
    )
    SnapshotTag.objects.bulk_create(
        [SnapshotTag(snapshot=s, tag=tag) for i, s in enumerate(rows) if i % 11] + [SnapshotTag(snapshot=s, tag=other) for s in rows[::2]],
    )
    ArchiveResult.objects.bulk_create([ArchiveResult(snapshot=s, plugin="title", status="succeeded") for s in rows[::3]])
    # The saved limit applies before the tag and search. Header sorts must
    # reorder all the confirmed hits without changing the limited folder.
    members = [i for i in range(len(rows)) if i % 17][-700:]
    hits = [i for i in members if i % 11 and i % 13]
    params = {"q": query, "folder": str(folder.pk), "tag": str(tag.pk), "folder_label": folder.name, "tag_label": tag.name}
    path = complete_search(admin_client, params)
    keys = {
        1: lambda i: rows[i].permissions,
        2: lambda i: rows[i].created_at,
        4: lambda i: rows[i].title,
        5: lambda i: int(i % 2 == 0),
        6: lambda i: rows[i].status,
        7: lambda i: int(i % 3 == 0),
        8: lambda i: i,
    }
    for column, key in keys.items():
        for descending in (False, True):
            order = ("-" if descending else "") + str(column) + (".-8" if column != 8 else ".4")
            expected = sorted(reversed(hits), key=key, reverse=descending)
            for view in (path, path + "grid/"):
                with CaptureQueriesContext(connection) as queries:
                    response = admin_client.get(view, {**params, "o": order, "p": 2, "sidebar_sort": "name"}, HTTP_HOST=ADMIN_TEST_HOST)
                assert response.status_code == 200
                cl = response.context["cl"]
                assert cl.search_stream_complete and cl.pagination_pending and cl.result_count == 101
                assert [row.pk for row in cl.result_list] == [rows[i].pk for i in expected[50:100]], (order, view)
                if "linksto:" in query:
                    assert all(hasattr(row, "search_rank") for row in cl.result_list)
                    assert not any("Quasarpaper" in q["sql"] for q in queries), "Sorting must reuse settled file results"
                else:
                    # SQL-backed searches must retain the predicate instead
                    # of using a frozen list of IDs from the stream.
                    assert any("Quasarpaper" in q["sql"] for q in queries)
                    assert all(rows[hits[-1]].pk.hex not in q["sql"] for q in queries if "Quasarpaper" in q["sql"])
                footer = admin_client.get(
                    view,
                    {**params, "o": order, "p": 2, "sidebar_sort": "name"},
                    HTTP_HOST=ADMIN_TEST_HOST,
                    HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination",
                )
                assert footer.status_code == 200 and footer.context["cl"].display_result_count == len(hits)


@pytest.mark.parametrize("params", [{"q": "meta:Research"}, {"q": "Research", "search_mode": "meta"}])
def test_sql_search_stream_and_sorted_pages_never_transfer_the_match_set(admin_client, crawl, params):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    rows = Snapshot.objects.bulk_create(
        Snapshot(crawl=crawl, url=f"https://arxiv.org/abs/2401.{i:05}", title=f"Research {1200 - i:04}", timestamp=str(1905300000 + i))
        for i in range(1200)
    )
    path = complete_search(admin_client, params)
    first = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    state = search_state(first.wsgi_request, get_admin_search_cache_key(first.wsgi_request))
    assert state is not None
    assert state["ids"][:50] == [row.pk.hex for row in first.context["cl"].result_list]
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(path + "grid/", {**params, "o": "4", "p": 2}, HTTP_HOST=ADMIN_TEST_HOST)
    cl = response.context["cl"]
    state = search_state(response.wsgi_request, get_admin_search_cache_key(response.wsgi_request))
    assert state is not None
    assert len(state["ids"]) <= cl.list_per_page + 1
    assert cl.pagination_pending and not cl.result_count_exact and cl.result_count == 101
    assert not any("COUNT(*)" in q["sql"] and 'FROM "core_snapshot"' in q["sql"] for q in queries)
    assert [s.pk for s in cl.result_list] == [s.pk for s in reversed(rows)][50:100]
    # An off-page hit must never be a parameter, even inside a packed array.
    assert all(rows[500].pk.hex not in q["sql"] for q in queries)
    assert not hasattr(response.wsgi_request, "_archivebox_search_ranks")
    footer = admin_client.get(
        path + "grid/",
        {**params, "o": "4", "p": 2},
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination",
    )
    assert footer.status_code == 200 and footer.context["cl"].display_result_count == len(rows)
    # A live predicate covers new matches and select-across without waiting
    # for a replacement stream or refreshing a cached list of identifiers.
    last = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/abs/2402.10000", title="Research 0000")
    first = admin_client.get(path, {**params, "o": "4"}, HTTP_HOST=ADMIN_TEST_HOST).context["cl"]
    assert first.result_list[0].pk == last.pk
    assert first.pagination_pending and first.result_count == 51
    footer = admin_client.get(path, {**params, "o": "4"}, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
    assert footer.status_code == 200 and footer.context["cl"].display_result_count == len(rows) + 1
    assert first.queryset.filter(pk=last.pk).exists()


@pytest.mark.parametrize("mode", ["query", "meta"])
def test_ranked_page_renders_while_metadata_scan_is_pending(admin_client, crawl, mode):
    import json

    from archivebox.crawls.models import Crawl

    early = Snapshot.objects.create(crawl=crawl, url="https://github.com/ArchiveBox/ArchiveBox", title="ArchiveBox")
    later_crawl = Crawl.objects.create(urls="https://archivebox.io/", created_by=crawl.created_by, config={"source": "github.com"})
    later = Snapshot.objects.create(crawl=later_crawl, url="https://archivebox.io/", title="Documentation")
    path = "/admin/core/snapshot/"
    params = {"q": "meta:github.com" if mode == "query" else "github.com", "search_mode": mode}
    blocked = threading.Event()
    release = threading.Event()
    concurrent = threading.Event()

    # Hold the real JSON scan at the database boundary. A heartbeat or an
    # early match count alone doesn't mean the browser can display any rows.
    def wait_for_preview(execute, sql, params, many, context):
        if "json_tree" in sql:
            blocked.set()
            assert release.wait(10)
        elif '"notes"' in sql and '"core_snapshot"' in sql and mode == "query":
            # Both SELECTs must be live before either finishes. Serial
            # fallback would still render the URL but stall sparse searches.
            assert blocked.wait(3)
            concurrent.set()
        return execute(sql, params, many, context)

    def observe_connection(sender, connection, **kwargs):
        if threading.current_thread().name.startswith(("admin-snapshot-search-stream", "search-sql")):
            connection.execute_wrappers.append(wait_for_preview)

    response = admin_client.get(
        path + "search-stream/",
        {**params, "search_url": path + "?" + urlencode(params)},
        headers={"X-ArchiveBox-Search-Page": "first", "X-ArchiveBox-Search-Fragments": "1"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200

    async def consume():
        stream = response._iterator
        try:
            async with asyncio.timeout(5):
                async for line in stream:
                    if line.startswith(b"first "):
                        preview = json.loads(line[6:])
                        assert not preview["done"] and preview["count"] == 1
                        assert early.pk.hex in preview["html"] and later.pk.hex not in preview["html"]
                        break
                else:
                    pytest.fail("Search finished before publishing a preview")
                assert await asyncio.to_thread(blocked.wait, 3)
                if mode == "query":
                    assert await asyncio.to_thread(concurrent.wait, 3)
            release.set()
            rows = [json.loads(line[5:]) async for line in stream if line.startswith(b"rows ")]
            assert rows[-1]["done"] and rows[-1]["count"] == 2
            assert any(later.pk.hex in row["html"] for row in rows)
        finally:
            release.set()
            await stream.aclose()

    connection_created.connect(observe_connection)
    try:
        async_to_sync(consume)()
    finally:
        connection_created.disconnect(observe_connection)
    settled = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST).context["cl"]
    assert [row.pk for row in settled.result_list] == [early.pk, later.pk]


def test_metadata_indexed_matches_obey_scope_and_boolean_operators(crawl, django_user_model):
    from archivebox.core.models import Tag
    from archivebox.crawls.models import Crawl
    from archivebox.search.interpreter import SnapshotSearch

    owner = django_user_model.objects.create_user(username="quartz")
    source = Crawl.objects.create(urls="https://archive.org/", created_by=owner)
    host = Snapshot.objects.create(crawl=crawl, url="https://quartz-scheduler.org/")
    title = Snapshot.objects.create(crawl=crawl, url="https://www.mindat.org/min-3337.html", title="Quartz crystal")
    tagged = Snapshot.objects.create(crawl=crawl, url="https://www.usgs.gov/")
    tag = Tag.objects.create(name="quartz")
    tagged.tags.add(tag)
    title.tags.add(tag)
    owned = Snapshot.objects.create(crawl=source, url="https://archive.org/")
    late = Snapshot.objects.create(crawl=crawl, url="https://archivebox.io/", config={"material": "quartz"})
    scope = Snapshot.objects.exclude(url="https://www.usgs.gov/").order_by()
    for expression, public, early, all_hits in (
        ("meta:quartz", False, [host, title, owned], [host, title, owned, late]),
        ("meta:quartz", True, [host, title], [host, title]),
        ("meta:quartz AND ~title:crystal", False, [host, owned], [host, owned, late]),
        ("meta:Quartz", False, [title], [title]),
    ):
        search = SnapshotSearch(scope, expression, public=public, streaming=True)
        quick, _ = search.indexed_bounds
        assert set(search.indexed_witnesses(quick)) == {s.pk for s in early}
        assert set(search.stream()) == {s.pk for s in all_hits}
        assert set(require(search.sql_queryset(ranked=True, settled=True)).values_list("pk", flat=True)) == {s.pk for s in all_hits}
    search = SnapshotSearch(Snapshot.objects.filter(pk=tagged.pk), "meta:quartz", public=True)
    assert list(search.indexed_witnesses(search.indexed_bounds[0])) == [tagged.pk]


@pytest.mark.parametrize("field", ["plugins:pdf", "filetype:pdf"])
def test_ordered_stream_continues_past_sparse_related_matches(crawl, field):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import ArchiveResult
    from django_abx_search.pagination.paginators import iter_queryset_page
    from archivebox.search.interpreter import SnapshotSearch

    rows = Snapshot.objects.bulk_create(
        Snapshot(
            crawl=crawl,
            url=f"https://arxiv.org/abs/2401.{i:05}",
            timestamp=str(1905000000 + i),
            title="Omit" if i % 9 == 0 else "Paper",
            config={"PERMISSIONS": "public" if i % 7 else "private"},
        )
        for i in range(300)
    )
    ArchiveResult.objects.bulk_create(
        ArchiveResult(snapshot=row, plugin="pdf", status="succeeded", output_files={"paper.pdf": {"size": 123}})
        for i, row in enumerate(rows)
        if i < 180 or i == 299
    )
    base = Snapshot.objects.values_list("pk", flat=True)
    scope = base.filter(permissions="public").order_by("-created_at", "-pk")
    query = SnapshotSearch(scope, f"({field} OR title:unmatched) AND ~title:Omit").sql_queryset()
    assert query is not None
    expected = list(query[:22])
    assert len(expected) == 22 and expected[0] == rows[-1].pk
    with CaptureQueriesContext(connection) as queries:
        page = list(iter_queryset_page(query, base_queryset=base, start=0, size=11, chunk_size=1))
    assert page == expected[:11]
    assert list(iter_queryset_page(query, base_queryset=base, start=11, size=11, chunk_size=1)) == expected[11:]
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + queries[-1]["sql"])
            plan = [r[-1] for r in cursor.fetchall()]
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan, plan


def test_indexed_search_proofs_compose_with_other_operators(crawl):
    from archivebox.search.interpreter import SnapshotSearch

    first = Snapshot.objects.create(crawl=crawl, url="https://arxiv.org/", title="Research publications")
    second = Snapshot.objects.create(crawl=crawl, url="https://www.nature.com/", title="New research")
    third = Snapshot.objects.create(crawl=crawl, url="https://www.science.org/", title="Research news")
    second.save_tags(["pocket"])
    third.save_tags(["pocket"])
    scope = Snapshot.objects.exclude(pk=third.pk).order_by()
    for expr, early in [
        ("title:research", {first.pk}),
        ("title:research OR tags:pocket", {first.pk, second.pk}),
        ("title:research AND ~tags:pocket", {first.pk}),
        ("(title:research OR tags:pocket) AND ~domain:arxiv.org", {second.pk}),
    ]:
        search = SnapshotSearch(scope, expr, streaming=True)
        proof = search.indexed_bounds[0]
        assert proof and set(search.indexed_witnesses(proof)) == early
        expected = set(require(search.sql_queryset()).values_list("pk", flat=True))
        assert early <= expected
        assert set(search.stream()) == expected


@pytest.mark.parametrize("query", ["title:research", "tags:pocket", "(title:research OR tags:pocket) AND ~domain:github.com"])
def test_streamed_index_match_is_reconciled_with_the_scoped_page(admin_client, crawl, query):
    import json
    from archivebox.search.views import streamed_page_ids

    folder = Folder.objects.create(name="Papers")
    early = Snapshot.objects.create(crawl=crawl, folder=folder, url="https://arxiv.org/", title="Research publications")
    early.save_tags(["pocket"])
    late = Snapshot.objects.create(crawl=crawl, folder=folder, url="https://www.nature.com/", title="New research")
    late.save_tags(["pocket notes"])
    outside = Snapshot.objects.create(crawl=crawl, url="https://www.science.org/", title="Research news")
    outside.save_tags(["pocket"])
    path = "/admin/core/snapshot/grid/"
    params = {"q": query, "folder": str(folder.pk)}
    response = admin_client.get(
        "/admin/core/snapshot/search-stream/",
        {**params, "search_url": path + "?" + urlencode(params)},
        headers={"X-ArchiveBox-Search-Page": "first", "X-ArchiveBox-Search-Fragments": "1"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200

    async def consume():
        return [json.loads(line.split(b" ", 1)[1]) async for line in response.streaming_content if line.startswith((b"first ", b"rows "))]

    fragments = async_to_sync(consume)()
    assert early.pk.hex in fragments[0]["html"] and late.pk.hex not in fragments[0]["html"]
    assert all(outside.pk.hex not in fragment["html"] for fragment in fragments)
    assert fragments[-1]["count"] == 2
    current = admin_client.get(
        path,
        params,
        HTTP_HOST=ADMIN_TEST_HOST,
        headers={
            "X-ArchiveBox-Search-Page": response["X-ArchiveBox-Search-Page"],
            "X-ArchiveBox-Search-Generation": response["X-ArchiveBox-Search-Generation"],
        },
    )
    assert streamed_page_ids(current.wsgi_request) == [late.pk, early.pk]
    assert [row.pk for row in current.context["cl"].result_list] == [late.pk, early.pk]


@pytest.mark.parametrize(
    "params",
    [
        {"q": "meta:python.org"},
        {"q": "python.org", "search_mode": "meta"},
        {"q": "meta:python.org OR (url:python.org AND linksto:python.org)"},
    ],
)
def test_bulk_action_after_search_cache_miss(admin_client, crawl, params):
    matches = [Snapshot.objects.create(crawl=crawl, url=url) for url in ("https://www.python.org/", "https://docs.python.org/3/")]
    other = Snapshot.objects.create(crawl=crawl, url="https://www.djangoproject.com/")
    original_tags = set(other.tags.values_list("pk", flat=True))
    path = complete_search(admin_client, params)
    # A POST can land on a different machine with an empty local cache.
    caches["search_results"].clear()
    response = admin_client.post(
        path + "?" + urlencode(params),
        {"action": "add_tags", "index": "0", "tags": "Python", "select_across": "1", "_selected_action": str(matches[0].pk)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert set(Snapshot.objects.filter(tags__name="Python").values_list("pk", flat=True)) == {row.pk for row in matches}
    assert set(other.tags.values_list("pk", flat=True)) == original_tags


def test_partial_search_cancels_bulk_action(admin_client, crawl):
    match = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/")
    # Without a saved document we cannot rule out links to the target.
    Snapshot.objects.create(crawl=crawl, url="https://www.djangoproject.com/")
    params = {"q": "meta:python.org OR linksto:python.org"}
    path = complete_search(admin_client, params)
    response = admin_client.post(
        path + "?" + urlencode(params),
        {"action": "add_tags", "index": "0", "tags": "Python", "select_across": "1", "_selected_action": str(match.pk)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 400
    assert b"Search did not finish" in response.content
    assert not Snapshot.objects.filter(tags__name="Python").exists()
