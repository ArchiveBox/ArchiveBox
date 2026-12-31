from archivebox.tests import require
import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext

from archivebox.core.models import Folder, Snapshot, SnapshotTag, Tag
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("ordering", ["4.-2", "-8.-2", "-5.-2", "-7.-2"])
@pytest.mark.parametrize("filtered", [False, True])
def test_admin_sort_pages_hydrate_only_displayed_snapshot_ids(admin_client, admin_user, ordering, filtered):
    set_machine_config(SNAPSHOTS_PER_PAGE=10)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="Paged news")
    tags = [Tag.objects.create(name=f"Page tag {index}") for index in range(3)]
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/item?id={index}",
                timestamp=str(1900400000 + index),
                title=f"News {index % 7}",
                output_size=index % 9,
                crawl=crawl,
                folder=folder if index % 5 else None,
            )
            for index in range(35)
        ],
    )
    SnapshotTag.objects.bulk_create(
        [SnapshotTag(snapshot=snapshot, tag=tag) for index, snapshot in enumerate(snapshots) for tag in tags[: index % 3]],
    )
    params = {"o": ordering, "p": 2}
    if filtered:
        params["folder"] = str(folder.pk)
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    changelist = response.context["cl"]
    expected = list(changelist.queryset.values_list("pk", flat=True)[10:20])
    assert [snapshot.pk for snapshot in changelist.result_list] == expected
    with CaptureQueriesContext(connection) as row_queries:
        for snapshot in changelist.result_list:
            assert snapshot.crawl.created_by.username == admin_user.username
            snapshot_tags = list(snapshot.tags.all())
            if ordering == "-5.-2":
                assert snapshot.tag_count == len(snapshot_tags)
            if ordering == "-7.-2":
                assert snapshot.ar_succeeded_count == 0
    assert len(row_queries) == 0
    assert changelist.next_page_url
    page_reads = [query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"] and "LIMIT 11 OFFSET 10" in query["sql"]]
    assert len(page_reads) == 1
    # A correlated count already targets one snapshot. Grouping each probe
    # by that same ID makes SQLite compare the UUID on every related row.
    assert "GROUP BY" not in page_reads[0]
    selected_columns = page_reads[0].split(" FROM ")[0]
    assert '"url"' not in selected_columns, "Sorting and skipping rows must not read their payload columns"
    assert '"crawl_id"' not in selected_columns
    crawl_reads = [query["sql"] for query in queries if 'FROM "crawls_crawl"' in query["sql"] and " IN " in query["sql"]]
    # Before the first progress poll the Library also probes runnable statuses.
    # That query may return one flag, but only the page query may fetch crawl IDs.
    progress = [sql for sql in crawl_reads if '"crawls_crawl"."status" IN ' in sql]
    assert len(progress) <= 1
    if progress:
        assert progress[0].endswith("LIMIT 1")
        assert '"crawls_crawl"."id"' not in progress[0]
    assert len(crawl_reads) == 1 + len(progress)
    assert sum('"crawls_crawl"."id"' in sql for sql in crawl_reads) == 1


def test_snapshot_page_does_not_count_all_matches(admin_client, admin_user):
    set_machine_config(SNAPSHOTS_PER_PAGE=10)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="News", rules={"field": "title", "lookup": "icontains", "value": "news"})
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://news.ycombinator.com/item?id={i}", timestamp=str(1900000000 + i), title="news", crawl=crawl)
            for i in range(25)
        ],
    )
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/", {"folder": folder.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert len(response.context["cl"].result_list) == 10
    assert not any("COUNT(" in query["sql"].upper() and "core_snapshot" in query["sql"] for query in queries)
    assert b"Select all matching snapshots" in response.content
    for page, expected in [(2, 10), (3, 5)]:
        response = admin_client.get("/admin/core/snapshot/", {"folder": folder.pk, "p": page}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert len(response.context["cl"].result_list) == expected
    assert response.context["cl"].display_result_count == len(snapshots)


@pytest.mark.parametrize("value", ["public", "private", "unlisted"])
def test_permission_smart_folder_pages_keep_search_semantics(admin_client, admin_user, value):
    set_machine_config(SNAPSHOTS_PER_PAGE=3)
    crawl = Crawl.objects.create(urls="https://lobste.rs/", created_by=admin_user)
    folder = Folder.objects.create(name=value.title(), rules={"query": f"permissions:{value}"})
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://lobste.rs/s/{i}", timestamp=str(1900600000 + i), crawl=crawl, config={"PERMISSIONS": permission})
            for i, permission in enumerate(["public", "private", "unlisted"] * 6 + [value.upper(), "legacy-" + value])
        ],
    )
    expected = [r.pk for r in reversed(rows) if value in r.config["PERMISSIONS"].lower()]
    params = {"folder": folder.pk, "folder_label": "Different name", "p": 2}
    response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    cl = response.context["cl"]
    assert [obj.pk for obj in cl.result_list] == expected[3:6]
    assert list(cl.queryset.values_list("pk", flat=True)) == expected
    if connection.vendor == "sqlite":
        plan = cl.queryset.order_by().values("pk").explain()
        assert "SEARCH core_snapshot USING INDEX core_snapshot_permissions_" in plan, plan


@pytest.mark.parametrize(
    "rules",
    [
        {"query": "permissions:public"},
        {"field": "output_size", "lookup": "gte", "value": {"amount": "1", "unit": "GB"}},
        {
            "op": "AND",
            "rules": [
                {"field": "output_size", "lookup": "gte", "value": {"amount": "1", "unit": "GB"}},
                {"field": "output_size", "lookup": "lt", "value": {"amount": "2", "unit": "GB"}},
            ],
        },
    ],
)
def test_indexed_smart_grid_fetches_exact_pages_lazily(admin_client, admin_user, rules):
    from lxml.html import fromstring

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="Stored captures", rules=rules)
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/item?id={i}",
                timestamp=str(1900905000 + i),
                crawl=crawl,
                config={"PERMISSIONS": "public"},
                output_size=1_000_000_000,
                status="sealed",
            )
            for i in range(74)
        ],
    )
    Snapshot.objects.create(url="https://lobste.rs/", crawl=crawl, output_size=999_999_999, config={"PERMISSIONS": "private"})
    path = "/admin/core/snapshot/grid/"
    params = {"folder": folder.pk, "folder_label": folder.name}
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    assert not any("COUNT(" in q["sql"] and 'FROM "core_snapshot"' in q["sql"] for q in queries)
    seen = []
    for page, count in [(1, 50), (2, 24)]:
        assert response.status_code == 200
        document = fromstring(response.content)
        cards = document.xpath('//section[@class="cards"]/div/@data-snapshot-id')
        assert len(cards) == count
        seen.extend(cards)
        footer = document.find_class("queryset-pagination")[0]
        if page == 1:
            assert "data-pagination-pending" in footer.attrib and footer.xpath('.//a[@rel="next"]')
            totals = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
            assert totals.status_code == 200
            footer = fromstring(totals.content)
        assert f"Page {page} of 2" in footer.text_content()
        assert footer.xpath(".//*[@data-pagination-count]/text()") == ["74"]
        if page == 1:
            (href,) = footer.xpath('.//a[@aria-label="Page 2"]/@href')
            assert "folder_label=Stored+captures" in href
            response = admin_client.get(path + href, HTTP_HOST=ADMIN_TEST_HOST)
    assert seen == [str(row.pk) for row in reversed(rows)]


def test_tag_name_smart_folder_preserves_date_pages_and_empty_tag_semantics(admin_client, admin_user):
    from archivebox.core.smart_folders import RuleQuery

    set_machine_config(SNAPSHOTS_PER_PAGE=2)
    crawl = Crawl.objects.create(urls="https://lobste.rs/", created_by=admin_user)
    rows = [Snapshot.objects.create(url=f"https://lobste.rs/s/{number}", crawl=crawl) for number in range(6)]
    rows[0].save_tags(["Research"])
    rows[1].save_tags(["research notes", "research bibliography"])
    rows[2].save_tags(["news"])
    rows[3].save_tags(["research notes"])
    rows[4].save_tags(["research notes", "other"])
    rule = {"field": "tags__name", "lookup": "icontains", "value": "research"}
    folder = Folder.objects.create(name="Research tags", rules=rule)
    compiler = RuleQuery()
    source = Snapshot.objects.all()
    expected = [rows[index].pk for index in (4, 3, 1, 0)]
    assert list(source.filter(compiler.folder(folder.pk)).order_by("-created_at", "-pk").values_list("pk", flat=True)) == expected
    assert set(source.filter(compiler.compile({**rule, "lookup": "not_contains"})).values_list("pk", flat=True)) == {rows[2].pk, rows[5].pk}
    assert set(source.filter(compiler.compile({**rule, "lookup": "isnull"})).values_list("pk", flat=True)) == {rows[5].pk}
    assert set(source.filter(compiler.compile({**rule, "lookup": "exact", "value": "Research"})).values_list("pk", flat=True)) == {
        rows[0].pk,
    }

    for page, selected in ((1, expected[:2]), (2, expected[2:])):
        with CaptureQueriesContext(connection) as queries:
            response = admin_client.get("/admin/core/snapshot/", {"folder": folder.pk, "p": page}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert [snapshot.pk for snapshot in response.context["cl"].result_list] == selected
        assert any('"core_snapshot_tags"' in query["sql"] and '."tag_id" IN (SELECT' in query["sql"] for query in queries)
        assert not any('INNER JOIN "core_tag"' in query["sql"] and "EXISTS(" in query["sql"] for query in queries)


@pytest.mark.django_db(transaction=True)
def test_display_count_refresh_aggregates_in_database_and_is_debounced(admin_user):
    from threading import enumerate as threads
    from django.db.backends.signals import connection_created
    from archivebox.progressmonitor.collection import snapshot_list_count

    folder = Folder.objects.create(name="Count refresh")
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://news.ycombinator.com/item?id={i}", timestamp=str(1900100000 + i), crawl=crawl, folder=folder)
            for i in range(1001)
        ],
        batch_size=100,
    )
    queryset = Snapshot.objects.filter(folder=folder)
    background_queries = []

    def record_query(execute, sql, params, many, context):
        background_queries.append(sql)
        return execute(sql, params, many, context)

    def record_connection(sender, connection, **kwargs):
        connection.execute_wrappers.append(record_query)

    connection_created.connect(record_connection)
    try:
        with CaptureQueriesContext(connection) as queries:
            assert snapshot_list_count(queryset) is None
        for thread in threads():
            if thread.name == "snapshot-list-count":
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        connection_created.disconnect(record_connection)
    assert len(queries) == 0
    snapshot_reads = [sql for sql in background_queries if 'FROM "core_snapshot"' in sql]
    assert len(snapshot_reads) == 1, snapshot_reads
    assert "COUNT(" in snapshot_reads[0].upper(), "Return an aggregate, never hydrate every snapshot UUID to count it"
    summary = snapshot_list_count(queryset)
    assert summary is not None
    assert summary["count"] == 1001
    Snapshot.objects.filter(pk=require(queryset.first()).pk).update(folder=None)
    assert snapshot_list_count(queryset) == summary
    assert queryset.count() == 1000


@pytest.mark.parametrize(
    "interval, first_order, extends_probe",
    [(11, "-created_at", True), (29, "-created_at", False), (11, "title", False)],
)
def test_ordered_page_probe_preserves_sparse_filters_and_order(admin_user, interval, first_order, extends_probe):
    from django_abx_search.pagination.paginators import queryset_page

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="Sparse")
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/item?id={i}",
                timestamp=str(1900200000 + i),
                crawl=crawl,
                title=None if i % interval == 0 else "exclude",
                folder=folder if first_order != "title" or i % 3 == 0 else None,
            )
            for i in range(400)
        ],
        batch_size=100,
    )
    base = Snapshot.objects.order_by(first_order, "-pk")
    query = base.filter(title__isnull=True, folder=folder)
    expected = list(query.all())
    with CaptureQueriesContext(connection) as queries:
        first = queryset_page(query, base_queryset=base, start=0, size=10)
    if first_order == "title" and connection.vendor == "sqlite":
        assert len(queries) == 1, "Sort the leading NULLs once in the filtered query"
    elif first_order != "title":
        assert any("LIMIT 80 OFFSET 80" in query["sql"] for query in queries) == extends_probe
        if extends_probe:
            assert len(queries) == 3, "Skip the full filtered query when the extra probe fills the page"
    second = queryset_page(query, base_queryset=base, start=10, size=10)
    assert first == expected[:10]
    assert second == expected[10:20]


@pytest.mark.parametrize("sort", ["title", "-title", "-downloaded_at"])
@pytest.mark.parametrize("page", [2, 7])
def test_nullable_smart_folder_sort_uses_bounded_order_index(admin_client, admin_user, sort, page):
    from datetime import timedelta

    from django.utils import timezone
    from archivebox.core.smart_folders import RuleQuery

    set_machine_config(SNAPSHOTS_PER_PAGE=10)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    source = Folder.objects.create(name="Nullable source")
    folder = Folder.objects.create(
        name="Nullable sort",
        rules={"field": "folder", "lookup": "in_folder", "value": str(source.pk), "sort": sort},
    )
    now = timezone.now()
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/item?id={index}",
                timestamp=str(1900600000 + index),
                title=f"News {index // 4}" if index % 3 else None,
                downloaded_at=now - timedelta(minutes=index // 4) if index % 3 else None,
                crawl=crawl,
                folder=source if index % 5 else None,
            )
            for index in range(80)
        ],
    )
    start = (page - 1) * 10
    expected = list(
        Snapshot.objects.filter(folder=source).order_by(*RuleQuery.ordering(folder)).values_list("pk", flat=True)[start : start + 10],
    )
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/", {"folder": folder.pk, "p": page}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert [snapshot.pk for snapshot in response.context["cl"].result_list] == expected
    probes = [query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"] and f"LIMIT {(start + 11) * 8})" in query["sql"]]
    assert len(probes) == 1, "Nullable sort fields must use the same bounded index probe as date ordering"
    assert "IN (SELECT" in probes[0], "Candidate IDs must remain inside SQL instead of being materialized and rebound in Python"
    assert "NULLS LAST" in probes[0]
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + probes[0])
            plan = " ".join(str(row[-1]) for row in cursor.fetchall())
        assert f"USING INDEX core_snapshot_{sort.lstrip('-')}_" in plan, plan


@pytest.mark.django_db(transaction=True)
def test_public_smart_name_is_independent_of_matches(admin_user):

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    smart = Folder.objects.create(name="Older news", rules={"field": "title", "lookup": "exact", "value": "older"})
    older = Snapshot.objects.create(url="https://news.ycombinator.com/older", title="older", crawl=crawl, config={"PERMISSIONS": "public"})
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/recent/{i}",
                timestamp=str(1900300000 + i),
                crawl=crawl,
                config={"PERMISSIONS": "private"},
            )
            for i in range(150)
        ],
        batch_size=100,
    )
    with CaptureQueriesContext(connection) as queries:
        assert smart.pk in {folder.pk for folder in Folder.tree(public=True)}
    assert len(queries) == 1 and "core_snapshot" not in queries[0]["sql"]
    older.config = {"PERMISSIONS": "private"}
    older.save(update_fields=["config"])
    assert smart.pk in {folder.pk for folder in Folder.tree(public=True)}
    Snapshot.objects.create(url="https://news.ycombinator.com/new-match", title="older", crawl=crawl, config={"PERMISSIONS": "public"})
    assert smart.pk in {folder.pk for folder in Folder.tree(public=True)}


def test_referenced_folder_deletion_preserves_smart_folder_rules():
    source = Folder.objects.create(name="Removed folder")
    smart = Folder.objects.create(name="Reference", rules={"field": "folder", "lookup": "in_folder", "value": str(source.pk)})
    with pytest.raises(ValidationError, match="Update the rules in Reference"):
        source.delete()
    assert Folder.objects.filter(pk=source.pk).exists()
    smart.refresh_from_db()
    assert smart.rules == {"field": "folder", "lookup": "in_folder", "value": str(source.pk)}
    smart.rules = {"field": "title", "lookup": "exact", "value": "Reference"}
    smart.save(update_fields=["rules"])
    source_id = source.pk
    source.delete()
    assert not Folder.objects.filter(pk=source_id).exists()
    assert smart.pk in {folder.pk for folder in Folder.tree(public=True)}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["folder", "domain", "tag"])
def test_revisit_snapshot_list_reuses_only_unchanged_rows(admin_client, admin_user, mode):
    from archivebox.core.models import ArchiveResult

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="News", rules={"field": "title", "lookup": "icontains", "value": "release"})
    tag = Tag.objects.create(name="Releases")
    snapshot = Snapshot.objects.create(url="https://news.ycombinator.com/news", title="Release notes", crawl=crawl, status="sealed")
    snapshot.tags.add(tag)
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="singlefile", status="succeeded", output_files={"index.html": {}})
    params = {mode: {"folder": str(folder.pk), "tag": tag.pk, "domain": "*.ycombinator.com"}[mode]}
    if mode != "folder":
        params["sidebar"] = mode + "s"

    def visit():
        response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        return response.content.split(b'<table id="result_list">', 1)[1].split(b"</table>", 1)[0]

    # The first admin page initializes Machine and API token records.
    admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    first = visit()
    assert b"Release notes" in first and b"abx-file-icon-singlefile" in first
    with CaptureQueriesContext(connection) as queries:
        assert visit() == first
    if connection.vendor == "sqlite":
        assert not any('FROM "core_archiveresult"' in q["sql"] for q in queries)
        assert not any('FROM "core_snapshot"' in q["sql"] and "LIMIT 51" in q["sql"] for q in queries)
    ArchiveResult.objects.filter(pk=result.pk).update(status="failed")
    assert b"abx-file-icon-singlefile" not in visit()
    newer = Snapshot.objects.create(url="https://news.ycombinator.com/newest", title="Another release", crawl=crawl, status="sealed")
    newer.tags.add(tag)
    changed = visit()
    assert changed.index(b"Another release") < changed.index(b"Release notes")


def test_dense_smart_folder_seeks_only_ordered_candidates(admin_client, admin_user):
    from django.utils import timezone

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="Public", rules={"query": "permissions:public"})
    rows = Snapshot.objects.bulk_create(
        Snapshot(
            url=f"https://news.ycombinator.com/item?id={i}",
            timestamp=str(1920900000 + i),
            crawl=crawl,
            config={"PERMISSIONS": "public" if i % 4 else "private"},
        )
        for i in range(2048)
    )
    # Page two crosses the boundary between tied and distinct timestamps.
    Snapshot.objects.filter(pk__in=[row.pk for row in rows[-120:]]).update(created_at=timezone.now())
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE core_snapshot")
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/", {"folder": folder.pk, "p": 2}, HTTP_HOST=ADMIN_TEST_HOST)
    cl = response.context["cl"]
    assert cl.pagination_pending and not cl.result_count_exact and cl.result_count == 101
    assert not any("COUNT(" in q["sql"] and 'FROM "core_snapshot"' in q["sql"] for q in queries)
    # Ordering, the filter picker and the compiled rules share the sidebar tree.
    assert len([q for q in queries if 'FROM "core_folder"' in q["sql"]]) == 1
    expected = sorted((row.pk for i, row in enumerate(rows) if i % 4), reverse=True)
    assert [row.pk for row in cl.result_list] == expected[50:100]
    if connection.vendor == "sqlite":
        sql = next(q["sql"] for q in queries if "LIMIT 51 OFFSET 50" in q["sql"])
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql)
            plan = " ".join(row[-1] for row in cursor.fetchall())
        assert "core_snapshot_created_at_" in plan, plan
        assert "USING INTEGER PRIMARY KEY (rowid=?)" in plan, plan
    footer = admin_client.get(
        "/admin/core/snapshot/",
        {"folder": folder.pk, "p": 2},
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination",
    )
    assert footer.status_code == 200 and footer.context["cl"].display_result_count == 1536

    # A single status fills the entire order index. Walking that index
    # would still have to sort every matching UUID to resolve the ties.
    folder.rules = {"query": "permissions:public", "sort": "-status"}
    folder.save()
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/grid/", {"folder": folder.pk, "p": 2}, HTTP_HOST=ADMIN_TEST_HOST)
    assert [row.pk for row in response.context["cl"].result_list] == expected[50:100]
    if connection.vendor == "sqlite":
        sql = next(q["sql"] for q in queries if "LIMIT 51 OFFSET 50" in q["sql"])
        assert "EXISTS" not in sql and "rowid IN" not in sql, sql


@pytest.mark.parametrize("mode", ["tag", "domain", "folder", "union"])
def test_large_scope_reads_in_date_order_with_existing_indexes(admin_client, admin_user, mode):
    from django.utils import timezone

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    tag = Tag.objects.create(name="Technology")
    rule = {"field": "domain", "lookup": "exact", "value": "news.ycombinator.com"}
    # Repeated alternatives are possible after editing a saved search.
    # The result still has one entry per snapshot and one index to count.
    folder = Folder.objects.create(name="News", rules={"op": "OR", "rules": [rule, rule]} if mode == "union" else rule)
    rows = Snapshot.objects.bulk_create(
        [Snapshot(url=f"https://news.ycombinator.com/item?id={i}", timestamp=str(1900900000 + i), crawl=crawl) for i in range(630)],
    )
    Snapshot.objects.filter(crawl=crawl).update(created_at=timezone.now())
    SnapshotTag.objects.bulk_create([SnapshotTag(snapshot=row, tag=tag) for row in rows])
    Snapshot.objects.create(url="https://lobste.rs/", crawl=crawl)
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE core_snapshot")
    key = "folder" if mode == "union" else mode
    params = {key: {"tag": tag.pk, "domain": "*.ycombinator.com", "folder": str(folder.pk)}[key], "p": 2}
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.context["cl"].pagination_pending and response.context["cl"].result_count == 101
    assert [obj.pk for obj in response.context["cl"].result_list] == sorted((row.pk for row in rows), reverse=True)[50:100]
    if connection.vendor == "sqlite":
        sql = next(q["sql"] for q in queries if "LIMIT 51 OFFSET 50" in q["sql"])
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql)
            plan = " ".join(str(row[-1]) for row in cursor.fetchall())
        assert "core_snapshot_created_at_" in plan, plan
    footer = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
    assert footer.status_code == 200 and footer.context["cl"].display_result_count == 630


@pytest.mark.django_db(transaction=True)
def test_snapshot_sidebar_switch_preserves_return_url_and_uncached_fallback(admin_client, snapshot, settings, tmp_path):
    from lxml.html import fromstring

    path = "/admin/core/snapshot/"
    snapshot.save_tags(["Research"])
    assert admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    folders = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    tags = admin_client.get(path, {"sidebar": "tags"}, HTTP_HOST=ADMIN_TEST_HOST)
    if connection.vendor == "sqlite":
        assert tags.context["cl"].snapshot_cached_rows
    first = fromstring(folders.content)
    second = fromstring(tags.content)
    link = '//table[@id="result_list"]//th[@class="field-created_at_display"]/a/@href'
    assert "sidebar" not in first.xpath(link)[0]
    assert "sidebar%3Dtags" in second.xpath(link)[0]
    csrf = '//form[@id="changelist-form"]/input[@name="csrfmiddlewaretoken"]/@value'
    assert first.xpath(csrf)[0] != second.xpath(csrf)[0]

    # A file in place of the scratch directory prevents both reads and writes.
    blocked = tmp_path / "unavailable"
    blocked.write_text("occupied")
    settings.CACHES = {**settings.CACHES, "search_results": {**settings.CACHES["search_results"], "LOCATION": blocked}}
    response = admin_client.get(path, {"sidebar": "tags"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert not response.context["cl"].snapshot_cached_rows
    assert response.context["sidebar_entries"][0]["name"] == "Research"
    assert fromstring(response.content).xpath(link) == second.xpath(link)


def test_sidebar_ordering_preserves_scope_and_uses_existing_indexes(admin_client, admin_user):
    from archivebox.core.models import ArchiveResult

    set_machine_config(SNAPSHOTS_PER_PAGE=10)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    folder = Folder.objects.create(name="Reading")
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://news.ycombinator.com/item?id={i}",
                title=None if i % 7 == 0 else f"Story {i % 13}",
                crawl=crawl,
                folder=folder if i % 9 else None,
                timestamp=str(1920300000 + i),
                output_size=i % 41,
                status="sealed" if i % 4 else "queued",
                config={"PERMISSIONS": "public" if i % 3 else "private"},
            )
            for i in range(630)
        ],
    )
    tag = Tag.objects.create(name="Articles")
    SnapshotTag.objects.bulk_create([SnapshotTag(snapshot=s, tag=tag) for s in rows[::2]])
    ArchiveResult.objects.bulk_create([ArchiveResult(snapshot=s, plugin="title", status="succeeded") for s in rows[::5]])
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE core_snapshot")

    for column in (1, 2, 4, 5, 6, 7, 8):
        # The first header click retains the previous sort as a tie-breaker.
        for ordering in (str(column), f"-{column}", f"{column}.-2" if column != 2 else "2.-8"):
            params = {"folder": folder.pk, "o": ordering, "p": 2}
            with CaptureQueriesContext(connection) as queries:
                response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            cl = response.context["cl"]
            assert cl.pagination_pending and not cl.result_count_exact and cl.result_count == 21
            assert [s.pk for s in cl.result_list] == list(cl.queryset.values_list("pk", flat=True)[10:20])
            assert all(s.folder_id == folder.pk for s in cl.result_list)
            if connection.vendor == "sqlite":
                sql = next(q["sql"] for q in queries if "LIMIT 11 OFFSET 10" in q["sql"])
                with connection.cursor() as cursor:
                    cursor.execute("EXPLAIN QUERY PLAN " + sql)
                    plan = " ".join(str(row[-1]) for row in cursor.fetchall())
                if column in (5, 7):
                    assert "USE TEMP B-TREE FOR GROUP BY" not in plan and 'GROUP BY "core_snapshot".' not in sql, plan
                    assert "COVERING INDEX" in plan, plan
                else:
                    field = cl.queryset.query.order_by[0].lstrip("-")
                    if field == "status":
                        # Either index supplies the leading status order. SQLite
                        # can choose the composite one without doing extra work.
                        assert "USING INDEX core_snapshot_status_" in plan or "USING INDEX snapshot_status_modified_idx" in plan, (
                            plan,
                            sql,
                        )
                        assert "USING COVERING INDEX core_snapshot_folder_id_" in plan, (plan, sql)
                    else:
                        assert f"core_snapshot_{field}_" in plan, (plan, sql)
            footer = admin_client.get(
                "/admin/core/snapshot/",
                params,
                HTTP_HOST=ADMIN_TEST_HOST,
                HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination",
            )
            assert footer.status_code == 200 and footer.context["cl"].display_result_count == 560
