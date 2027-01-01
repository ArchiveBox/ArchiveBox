"""Snapshot lists retain full display totals without counting on every request."""

from archivebox.tests import profile_stats, require
from threading import enumerate as threads
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def paginated_snapshots(crawl):
    from archivebox.core.models import Snapshot

    cache.clear()
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://example.com/page/{index}",
                title=f"Capture {index}",
                timestamp=str(1900500000 + index),
                crawl=crawl,
                status="sealed",
            )
            for index in range(123)
        ],
    )
    yield
    for thread in threads():
        if thread.name in {"snapshot-list-count", "collection-summary", "crawl-summary"}:
            thread.join(timeout=10)
            assert not thread.is_alive()
    cache.clear()


def test_cold_snapshot_list_uses_existing_statistics_for_total_and_page_links(admin_client, paginated_snapshots):
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE core_snapshot")
            with CaptureQueriesContext(connection) as queries:
                response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
            transaction.set_rollback(True)
    finally:
        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE sqlite_schema")
    assert response.status_code == 200
    changelist = response.context_data["cl"]
    assert changelist.display_result_count == 123
    html = response.content.decode()
    assert 'aria-label="Page 3"' in html
    assert "of ≈3" in html
    assert not any("COUNT(*)" in query["sql"] and 'FROM "core_snapshot"' in query["sql"] for query in queries)


def test_old_layout_without_upgrade_activity_stays_hidden(admin_client, paginated_snapshots):
    from datetime import timedelta

    from django.core.cache import caches
    from django.utils import timezone
    from archivebox.config import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    from archivebox.tests.test_ui_admin_links import _create_machine

    machine = Machine.current()
    Process.objects.create(machine=machine, process_type="server", status="running")
    # Replaced containers can leave running server rows behind. An idle
    # server's runner, on the other hand, still renews its heartbeat.
    retired, idle = _create_machine(), _create_machine()
    Machine.objects.filter(pk=idle.pk).update(stats={"node": "idle", "archivebox_version": "0.9.5"})
    past = timezone.now() - timedelta(hours=1)
    for peer in (retired, idle):
        server = Process.objects.create(machine=peer, process_type="server", status="running", created_at=past)
        Process.objects.filter(pk=server.pk).update(modified_at=past)
    Process.objects.create(machine=idle, process_type="orchestrator", status="running", created_at=past)
    expired = Process.objects.create(machine=retired, process_type="orchestrator", worker_type=RUNNER_ACTIVE_WORKER_TYPE, status="running")
    Process.objects.filter(pk=expired.pk).update(modified_at=timezone.now() - timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS + 1))
    Snapshot.objects.filter(title="Capture 0").update(fs_version="0.9.0")
    caches["progress"].clear()
    try:
        url = reverse("admin:core_snapshot_changelist")
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        for thread in threads():
            if thread.name == "collection-summary":
                thread.join(timeout=10)
                assert not thread.is_alive()
        # A cold page can receive live progress, but old rows alone are not activity.
        html = page.content.decode().split('id="archivebox-migrations"', 1)[1].split("</details>", 1)[0]
        assert html.startswith(" hidden>")
        assert "abx-chip serving" in html
        assert 'aria-label="Upgrading storage"' in html and "FS pending" not in html
        assert "0.9.0" in html and "0.9.5" in html
        assert "abx-db" not in html and "core." not in html
        assert "archivebox update" not in html and "Stop servers" not in html
        poll = admin_client.get(reverse("live_progress"), {"metrics": "1", "poll": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
        name = (machine.stats or {}).get("node") or machine.hostname
        assert poll.json()["collection"]["nodes"] == {name: CONSTANTS.VERSION, "idle": "0.9.5"}
        sample = poll.json()["collection"]["migration"]
        assert (sample["done"], sample["total"]) == (122, 123)
        assert not sample.get("rate")
        idle_page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).content
        assert b'id="archivebox-migrations" hidden' in idle_page and b'data-done="122"' in idle_page
        # The live version index wins over a cached, unfinished progress sample.
        Snapshot.objects.filter(title="Capture 0").update(fs_version=Snapshot._fs_current_version())
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        assert b'id="archivebox-migrations"' not in page.content
        assert b"abx-chip serving" not in page.content and b"migration-progress.js" not in page.content
        assert b'class="abx-state"' not in page.content and b"FS pending" not in page.content
    finally:
        caches["progress"].clear()


def test_unfiltered_snapshot_list_reuses_collection_total_without_starting_a_second_count(admin_client, admin_user, paginated_snapshots):
    from threading import current_thread

    from django.db.backends.signals import connection_created

    from archivebox.progressmonitor.collection import collection_summary

    collection_summary(admin_user)
    for thread in threads():
        if thread.name == "collection-summary":
            thread.join(timeout=10)
            assert not thread.is_alive()
    assert require(collection_summary(admin_user, refresh=False))["snapshots"] == 123

    count_connections = []

    def record_count_connection(sender, **kwargs):
        if current_thread().name == "snapshot-list-count":
            count_connections.append(kwargs["connection"])

    connection_created.connect(record_count_connection)
    try:
        response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
        for thread in threads():
            if thread.name == "snapshot-list-count":
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        connection_created.disconnect(record_count_connection)

    assert response.status_code == 200
    changelist = response.context_data["cl"]
    assert changelist.display_result_count == 123
    assert changelist.display_num_pages == 3
    assert count_connections == []


def test_unfiltered_snapshot_list_prefers_a_hydrated_list_total_to_planner_statistics(admin_client, admin_user, crawl, paginated_snapshots):
    from archivebox.core.models import Snapshot
    from django_migration_live_progress.progress import approximate_row_counts
    from archivebox.progressmonitor.collection import collection_summary, snapshot_list_count

    url = reverse("admin:core_snapshot_changelist")
    # The header's collection refresh can take the only count slot or supply
    # the same total before the list cache is consulted. Keep it cold here.
    with transaction.atomic():
        first = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert collection_summary(admin_user, refresh=False) is None
    queryset = first.context_data["cl"].queryset
    snapshot_list_count(queryset)
    for thread in threads():
        if thread.name == "snapshot-list-count":
            thread.join(timeout=10)
            assert not thread.is_alive()
    assert require(snapshot_list_count(queryset, refresh=False))["count"] == 123

    try:
        with transaction.atomic():
            Snapshot.objects.create(url="https://www.python.org/", crawl=crawl, status="sealed")
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE core_snapshot")
            assert approximate_row_counts(connection)["core_snapshot"] == 124
            response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
            transaction.set_rollback(True)
    finally:
        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE sqlite_schema")
    assert response.status_code == 200
    assert response.context_data["cl"].display_result_count == 123


def test_filtered_page_totals_keep_their_scope_and_new_pages(admin_client, crawl, paginated_snapshots):
    from archivebox.core.models import Snapshot
    from archivebox.progressmonitor.collection import snapshot_list_count

    Snapshot.objects.create(url="https://example.org/excluded", timestamp="1900600000", crawl=crawl, status="queued")
    url = reverse("admin:core_snapshot_changelist")
    response = admin_client.get(url, {"status__exact": "sealed"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    for thread in threads():
        if thread.name in {"snapshot-list-count", "collection-summary", "crawl-summary"}:
            thread.join(timeout=10)
            assert not thread.is_alive()
    snapshot_list_count(response.context_data["cl"].queryset)
    for thread in threads():
        if thread.name == "snapshot-list-count":
            thread.join(timeout=10)
            assert not thread.is_alive()

    response = admin_client.get(url, {"status__exact": "sealed", "p": 2}, HTTP_HOST=ADMIN_TEST_HOST)
    changelist = response.context_data["cl"]
    assert changelist.display_result_count == 123
    assert changelist.display_num_pages == 3
    last_link = changelist.display_page_links[-1]
    assert parse_qs(urlsplit(last_link["url"]).query) == {"p": ["3"], "status__exact": ["sealed"]}

    Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://example.org/new/{index}", timestamp=str(1900700000 + index), crawl=crawl, status="sealed")
            for index in range(50)
        ],
    )
    response = admin_client.get(url, {"status__exact": "sealed", "p": 3}, HTTP_HOST=ADMIN_TEST_HOST)
    changelist = response.context_data["cl"]
    assert changelist.display_result_count == 151
    assert changelist.display_num_pages == 4
    assert parse_qs(urlsplit(changelist.next_page_url).query) == {"p": ["4"], "status__exact": ["sealed"]}


@pytest.mark.parametrize("scope", ["folder", "unfiled", "tag", "tags__id__exact"])
def test_plain_scope_counts_use_existing_membership_indexes(admin_client, crawl, paginated_snapshots, scope):
    from archivebox.core.models import Folder, Snapshot, SnapshotTag, Tag

    is_tag = scope in {"tag", "tags__id__exact"}
    if scope == "folder":
        selected = Folder.objects.create(name="Selected folder")
        Snapshot.objects.update(folder=selected)
    elif is_tag:
        selected = Tag.objects.create(name="Selected tag")
        SnapshotTag.objects.bulk_create([SnapshotTag(snapshot_id=pk, tag=selected) for pk in Snapshot.objects.values_list("pk", flat=True)])
    else:
        selected = Folder.objects.create(name="Other folder")
    Snapshot.objects.create(
        url="https://example.org/outside-scope",
        timestamp="1900800000",
        crawl=crawl,
        status="sealed",
        folder=selected if scope == "unfiled" else None,
    )
    params = {"folder": "unfiled"} if scope == "unfiled" else {scope: str(selected.pk)}
    params["sidebar"] = "tags" if is_tag else "folders"
    if is_tag:
        # Isolate paginator SQL from the separate count-ranked sidebar.
        params["sidebar_sort"] = "name"
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(reverse("admin:core_snapshot_changelist"), params, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    changelist = response.context_data["cl"]
    assert not changelist.result_count_exact and changelist.pagination_pending
    assert changelist.result_count == 51 and len(changelist.result_list) == 50
    assert changelist.next_page_url and b"data-pagination-pending" in response.content
    tables = (Snapshot._meta.db_table, SnapshotTag._meta.db_table)
    assert not any("COUNT(" in q["sql"].upper() and any(f'"{table}"' in q["sql"] for table in tables) for q in queries)
    if is_tag:
        assert not any(query["sql"].startswith('SELECT DISTINCT "core_snapshot"."id" AS "pk"') for query in queries), (
            "A single tag cannot duplicate snapshots during ID selection"
        )
    with CaptureQueriesContext(connection) as queries:
        footer = admin_client.get(
            reverse("admin:core_snapshot_changelist"),
            params,
            HTTP_HOST=ADMIN_TEST_HOST,
            HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination",
        )
    assert footer.status_code == 200
    changelist = footer.context["cl"]
    assert changelist.display_result_count == 123
    assert changelist.result_count_exact
    assert changelist.display_num_pages == 3
    assert parse_qs(urlsplit(changelist.display_page_links[-1]["url"]).query) == {
        "p": ["3"],
        **{key: [value] for key, value in params.items()},
    }
    counts = [
        query["sql"] for query in queries if "COUNT(" in query["sql"].upper() and any(f'"{table}"' in query["sql"] for table in tables)
    ]
    assert len(counts) == 1, counts
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + counts[0])
            plan = " ".join(str(row[-1]) for row in cursor.fetchall())
        assert "SEARCH" in plan and "COVERING INDEX" in plan, plan
        assert "SCAN core_snapshot" not in plan, plan
    if is_tag:
        assert '"core_snapshot"' not in counts[0], "Count indexed membership rows without fetching each snapshot"


def test_related_tag_lookup_keeps_distinct_matches_for_multiple_values(admin_client, paginated_snapshots):
    from archivebox.core.models import Snapshot, SnapshotTag, Tag

    first, second, third = Snapshot.objects.order_by("pk").values_list("pk", flat=True)[:3]
    tags = Tag.objects.bulk_create([Tag(name="First tag"), Tag(name="Second tag")])
    SnapshotTag.objects.bulk_create(
        [SnapshotTag(tag=tag, snapshot_id=pk) for tag, rows in zip(tags, [(first, second), (second, third)]) for pk in rows],
    )

    response = admin_client.get(
        reverse("admin:core_snapshot_changelist"),
        {"tags__id__exact": [tag.pk for tag in tags]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert sorted(obj.pk for obj in response.context_data["cl"].result_list) == [first, second, third]


@pytest.mark.parametrize(
    ("key", "value"),
    [("tags__id__exact", "not-a-tag-id"), ("tags__id__in", "1,not-a-tag-id"), ("tags__id__in", "1,")],
)
def test_snapshot_tag_id_lookup_keeps_django_policy(admin_client, admin_user, rf, key, value):
    from django.contrib.admin import ModelAdmin

    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.models import Snapshot

    url = reverse("admin:core_snapshot_changelist")
    malformed = admin_client.get(url, {key: value}, HTTP_HOST=ADMIN_TEST_HOST)
    assert malformed.status_code == 400

    model_admin = archivebox_admin.get_model_admin(Snapshot)
    request = rf.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    request.user = admin_user
    for lookup, value in (("title__exact", "Capture title"), ("tags__name__exact", "Tag name")):
        assert model_admin.lookup_allowed(lookup, value, request) == ModelAdmin.lookup_allowed(model_admin, lookup, value, request)


def test_viewer_waits_for_scroll_between_pages(live_server, browser_runtime, admin_user, crawl):
    import json

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Folder, Snapshot

    port = urlsplit(live_server.url).port
    set_machine_config(
        BASE_URL=f"http://archivebox.localhost:{port}",
        SERVER_SECURITY_MODE="safe-subdomains-fullreplay",
        SNAPSHOTS_PER_PAGE=2,
    )
    folder = Folder.objects.create(name="Discussions", rules={"viewer": "discussions"})
    for item in (1, 2, 3, 4, 5, 6):
        snapshot = Snapshot.objects.create(crawl=crawl, url=f"https://news.ycombinator.com/item?id={item}", title=f"Discussion {item}")
        output = snapshot.output_dir / "forumdl/DiscussionForumPosting.jsonld"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(
                {"@context": "https://schema.org", "@type": "DiscussionForumPosting", "url": snapshot.url, "headline": snapshot.title},
            ),
        )
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="forumdl",
            status="succeeded",
            output_files={"DiscussionForumPosting.jsonld": {"size": output.stat().st_size}},
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        url = f"http://admin.archivebox.localhost:{port}/admin/core/snapshot/"
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/core/snapshot/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(f"{url}?folder={folder.pk}&o=4")
        rows = page.locator("[data-snapshot-rows] > [data-snapshot-id]")
        expect(rows.first).to_be_visible()
        link = page.locator(f'[data-folder-id="{folder.pk}"] a.folder-link')
        link.hover()
        page.mouse.wheel(0, 240)
        page.wait_for_load_state("networkidle")
        expect(rows).to_have_count(2)
        assert link.evaluate("a => getComputedStyle(a.parentElement).cursor") == "pointer"
        # A short page has no scrollbar. A wheel gesture over the visible
        # rows should still load one more page, with the same folder and sort.
        rows.first.hover()
        with page.expect_request(lambda r: parse_qs(urlsplit(r.url).query).get("p") == ["2"]) as more:
            page.mouse.wheel(0, 240)
        assert parse_qs(urlsplit(more.value.url).query) == {"folder": [str(folder.pk)], "o": ["4"], "p": ["2"]}
        expect(rows).to_have_count(4)
        page.wait_for_load_state("networkidle")
        expect(rows).to_have_count(4)
        browser.close()


@pytest.mark.parametrize("scope", [None, "folder", "tag", "tags__id__exact"])
def test_snapshot_page_links_navigate_real_rows(live_server, browser_runtime, admin_user, crawl, paginated_snapshots, scope):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Folder, Snapshot, SnapshotTag, Tag
    from archivebox.progressmonitor.collection import collection_summary

    params = {}
    if scope == "folder":
        selected = Folder.objects.create(name="Browser folder")
        Snapshot.objects.update(folder=selected)
        params = {"folder": str(selected.pk)}
    elif scope in {"tag", "tags__id__exact"}:
        selected = Tag.objects.create(name="Browser tag")
        SnapshotTag.objects.bulk_create([SnapshotTag(snapshot_id=pk, tag=selected) for pk in Snapshot.objects.values_list("pk", flat=True)])
        params = {scope: str(selected.pk)}
    if scope:
        Snapshot.objects.create(url="https://example.org/not-selected", timestamp="1900900000", crawl=crawl, status="sealed")
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    # Run the same real background aggregate as progress polling. Pagination
    # should reuse that completed sample on its first page load.
    collection_summary(admin_user)
    for thread in threads():
        if thread.name == "collection-summary":
            thread.join(timeout=10)
            assert not thread.is_alive()
    assert require(collection_summary(admin_user, refresh=False))["snapshots"] == (124 if scope else 123)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        admin_url = f"http://admin.archivebox.localhost:{port}"
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        if params:
            page.goto(f"{admin_url}/admin/core/snapshot/?{scope}={params[scope]}")
        expect(page.locator("input.action-select")).to_have_count(50)
        expect(page.locator(".paginator")).to_contain_text("123 snapshots")
        page.get_by_role("link", name="Page 3", exact=True).click()
        page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get("p") == ["3"])
        assert parse_qs(urlsplit(page.url).query) == {"p": ["3"], **{key: [value] for key, value in params.items()}}
        expect(page.locator("input.action-select")).to_have_count(23)
        expect(page.locator(".paginator")).to_contain_text("Page 3 of 3")
        expect(page.locator(".paginator").get_by_role("link", name="Next", exact=True)).to_have_count(0)
        page.get_by_role("link", name="Page 1", exact=True).click()
        expect(page.locator("input.action-select")).to_have_count(50)
        browser.close()


def test_snapshot_pagination_fits_the_table(live_server, browser_runtime, admin_user, crawl, paginated_snapshots, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine
    from archivebox.progressmonitor.collection import collection_summary

    # This browser uses one localhost origin, so finish that installation's
    # hosting configuration before testing clicks behind the setup wizard.
    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://example.org/page/{index}", timestamp=str(1901000000 + index), crawl=crawl, status="sealed")
            for index in range(1200)
        ],
    )
    collection_summary(admin_user)
    for thread in threads():
        if thread.name == "collection-summary":
            thread.join(timeout=10)
            assert not thread.is_alive()
    assert require(collection_summary(admin_user, refresh=False))["snapshots"] == 1323
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 900})
        page.goto(f"{live_server.url}/admin/login/?next=/admin/core/snapshot/%3Fp%3D12")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        pager = page.get_by_role("navigation", name="Snapshot pages")
        expect(pager.get_by_role("link", name="Page 4", exact=True)).to_be_visible()
        expect(pager.get_by_role("link", name="Page 27", exact=True)).to_be_visible()
        expect(pager.locator("[aria-current=page]")).to_have_text("12")
        pager.screenshot(path=str(tmp_path / "pagination.png"))
        # Compare computed properties separately so a regression identifies the mismatched color or border.
        style = "el => { const s = getComputedStyle(el); return [s.backgroundColor, s.borderTopColor, s.borderTopWidth]; }"
        assert pager.get_by_role("link", name="Next", exact=True).evaluate(style) == page.locator(
            "#changelist-toolbar-filter-toggle",
        ).evaluate(style)
        alignment = pager.evaluate(
            """nav => {
                const previous = nav.querySelector('a[rel=prev]').getBoundingClientRect();
                const next = nav.querySelector('a[rel=next]').getBoundingClientRect();
                const resultTable = document.querySelector('#result_list');
                const table = resultTable.getBoundingClientRect();
                const results = resultTable.closest('.results').getBoundingClientRect();
                const pager = nav.getBoundingClientRect();
                return {buttons: (previous.left + next.right) / 2, table: (table.left + table.right) / 2,
                    results: (results.left + results.right) / 2, pager: (pager.left + pager.right) / 2};
            }""",
        )
        assert abs(alignment["buttons"] - alignment["table"]) < 2, alignment
        page.set_viewport_size({"width": 390, "height": 800})
        expect(pager.get_by_role("link", name="Page 4", exact=True)).to_have_count(0)
        expect(pager.get_by_role("link", name="Page 13", exact=True)).to_be_visible()
        expect(pager.get_by_role("link", name="Page 27", exact=True)).to_be_visible()
        pager.get_by_role("link", name="Page 13", exact=True).click()
        expect(pager.locator("[aria-current=page]")).to_have_text("13")
        browser.close()


@pytest.mark.parametrize("path", ["/admin/core/snapshot/", "/admin/core/snapshot/grid/"])
def test_smart_folder_pagination_without_reloading_rows(admin_client, crawl, paginated_snapshots, path):
    from lxml.html import fromstring
    from archivebox.core.models import Folder, Snapshot

    folder = Folder.objects.create(name="Titles", rules={"field": "title", "lookup": "icontains", "value": "capture"})
    Snapshot.objects.create(url="https://lobste.rs/", title="Other", crawl=crawl)
    params = {"folder": str(folder.pk), "folder_label": folder.name, "p": "2"}
    with CaptureQueriesContext(connection) as queries:
        first = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    assert not any("COUNT(" in q["sql"].upper() and "core_snapshot" in q["sql"] for q in queries)
    assert fromstring(first.content).xpath("//nav[@data-pagination-pending]")
    with CaptureQueriesContext(connection) as queries:
        footer = admin_client.get(path, params, HTTP_HOST=ADMIN_TEST_HOST, HTTP_X_ARCHIVEBOX_SEARCH_FRAGMENT="pagination")
    assert footer.status_code == 200
    assert sum("COUNT(" in q["sql"].upper() and "core_snapshot" in q["sql"] for q in queries) == 1
    assert not any('FROM "core_archiveresult"' in q["sql"] for q in queries)
    nav = fromstring(footer.content)
    assert nav.tag == "nav"
    assert "Page 2 of 3" in nav.text_content()
    assert nav.xpath(".//*[@data-pagination-count]/text()") == ["123"]
    assert parse_qs(urlsplit(nav.xpath('.//a[@rel="next"]/@href')[0]).query) == {
        "p": ["3"],
        "folder": [str(folder.pk)],
        "folder_label": [folder.name],
    }


def test_filtered_snapshot_cells_match_django_without_per_cell_field_discovery(admin_client, paginated_snapshots):
    import cProfile

    from django.contrib.admin.templatetags.admin_list import results
    from archivebox.core.models import Folder

    folder = Folder.objects.create(name="Titles & URLs", rules={"field": "title", "lookup": "icontains", "value": "capture"})
    params = {"folder": str(folder.pk), "folder_label": folder.name, "p": "2", "o": "-2"}
    with cProfile.Profile() as profile:
        response = admin_client.get("/admin/core/snapshot/", params, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    cl = response.context["cl"]
    native = list(results(cl))
    assert len(native) == 50
    assert all(str(cell).encode() in response.content for row in native for cell in row)
    assert "_changelist_filters=" in "".join(native[0])
    calls = sum(stats[0] for (_, _, name), stats in profile_stats(profile).items() if name == "lookup_field")
    assert calls < len(native)


def test_switching_folders_reuses_toolbar_token_in_one_query(admin_client):
    from archivebox.core.models import Folder

    for permissions in ("public", "private"):
        folder = Folder.objects.create(name=permissions, rules={"field": "permissions", "lookup": "exact", "value": permissions})
        with CaptureQueriesContext(connection) as queries:
            response = admin_client.get("/admin/core/snapshot/", {"folder": str(folder.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert sum('FROM "api_apitoken"' in q["sql"] for q in queries) == 1


def test_live_smart_folder_totals_in_list_grid_and_public(live_server, browser_runtime, admin_user, crawl, paginated_snapshots):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Folder, Snapshot

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    Snapshot.objects.update(config={"PERMISSIONS": "public"})
    Snapshot.objects.create(url="https://lobste.rs/", title="Private Capture", crawl=crawl, config={"PERMISSIONS": "private"})
    folder = Folder.objects.create(name="Saved", rules={"field": "title", "lookup": "icontains", "value": "capture"})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        admin = f"http://admin.archivebox.localhost:{port}"
        page.goto(f"{admin}/admin/login/?next=/admin/core/snapshot/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.wait_for_url(f"{admin}/admin/core/snapshot/")
        for route in ("", "grid/"):
            page.goto(f"{admin}/admin/core/snapshot/{route}?folder={folder.pk}")
            expect(page.locator("input.action-select")).to_have_count(50)
            expect(page.locator(".paginator")).to_contain_text("Page 1 of 3 · 124 snapshots")
            expect(page.locator(".action-total-select").first).to_have_text("124")
            page.get_by_role("link", name="Page 3", exact=True).click()
            expect(page.locator("input.action-select")).to_have_count(24)
            expect(page.locator(".paginator")).to_contain_text("Page 3 of 3 · 124 snapshots")
        public = browser.new_page()
        public.goto(f"http://web.archivebox.localhost:{port}/public/?domain=*.example.com&sidebar=domains")
        expect(public.locator(".public-pagination")).to_contain_text("Page 1 of 3")
        expect(public.locator(".public-snapshot-count")).to_contain_text("1-50 of 123 (page 1 of 3)")
        public.get_by_role("link", name="Page 3", exact=True).click()
        expect(public.locator("tr.snapshot-row")).to_have_count(23)
        browser.close()
