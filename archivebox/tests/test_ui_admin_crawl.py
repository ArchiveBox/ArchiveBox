"""Crawl model and admin UI tests."""

import re

import pytest
from django.urls import reverse

from archivebox.core.models import Snapshot
from archivebox.crawls.admin import CrawlAdminForm
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.mark.django_db(transaction=True)
def test_crawl_config_links_and_save(admin_user, crawl, live_server, browser_runtime):
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.config.common import build_crawl_config_snapshot

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    # A real crawl includes multiline URL rules and masked, typed plugin values.
    crawl.config = build_crawl_config_snapshot(overrides={"CRAWL_MAX_URLS": 120, "SNAPSHOT_MAX_SIZE": 50000000})
    crawl.save()
    original = dict(crawl.config)
    url = origin + reverse("admin:crawls_crawl_change", args=[crawl.pk])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url("**/admin/")
        page.goto(url + "#id_snapshot_max_size")
        section = page.locator("fieldset.crawl-admin-config")
        expect(section.locator("#plugin-settings")).to_be_visible()
        expect(section.locator(".plugin-config-meta summary").first).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        expect(section.locator("#plugin-settings ~ .field-config .key-value-editor")).to_be_visible()
        # Even a non-default limit already has its own control in Crawl Defaults.
        expect(section.locator("#id_config_rows .key-value-row")).to_have_count(0)
        size = section.locator("#id_plugin_config__archivebox__SNAPSHOT_MAX_SIZE")
        expect(size).to_be_focused()
        size.locator("..").locator("select").select_option("MB")
        expect(size).to_have_value("50")
        size.fill("75")
        page.goto(url + "#id_max_urls")
        count = section.locator("#id_plugin_config__archivebox__CRAWL_MAX_URLS")
        expect(count).to_be_focused()
        expect(count).to_have_value("120")
        count.fill("150")
        expect(page.locator("select[data-config-key=PERMISSIONS]")).to_have_count(0)
        page.get_by_role("button", name="Share", exact=True).click()
        share = page.get_by_role("dialog", name="Share: Crawl example.com")
        expect(share.locator(".snapshot-owner")).to_contain_text(admin_user.username)
        expect(share.get_by_role("link", name="Edit individual snapshot permissions")).to_have_attribute(
            "href",
            reverse("admin:core_snapshot_changelist", query={"crawl": crawl.pk}),
        )
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/set-permissions/")) as changed:
            share.get_by_role("menuitemradio", name="Unlisted").click()
            share.locator("[data-share-save]").click()
        assert changed.value.json()["permissions"] == "unlisted"
        page.keyboard.press("Escape")
        with page.expect_response(lambda response: response.request.method == "POST" and response.url == url) as saved:
            page.locator(".admin-settings-save-footer [name=_continue]").click()
        assert saved.value.status == 302
        browser.close()
    crawl.refresh_from_db()
    assert crawl.config == {**original, "SNAPSHOT_MAX_SIZE": 75000000, "CRAWL_MAX_URLS": 150, "PERMISSIONS": "unlisted"}


def test_crawl_admin_change_diagram(admin_client, admin_user, crawl, snapshot):
    from lxml.html import fromstring

    from archivebox.core.models import ArchiveResult
    from archivebox.crawls.models import CrawlSchedule
    from archivebox.personas.models import Persona

    crawl.persona = Persona.objects.create(name="Reading", created_by=admin_user)
    crawl.save()
    response = admin_client.get(reverse("admin:crawls_crawl_change", args=[crawl.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    diagram = fromstring(response.content).find_class("crawl-diagram")[0]
    nodes = diagram.find_class("admin-node")
    assert [node.find("div/span").text for node in nodes] == ["Persona", "Crawl Job", "Snapshot", "Archive Result"]
    assert nodes[0].get("href") == reverse("admin:personas_persona_change", args=[crawl.persona_id])
    assert nodes[1].get("aria-current") == "page"
    assert len(diagram.find_class("admin-connector")) == len(nodes) - 1

    schedule = CrawlSchedule.objects.create(template=crawl, schedule="@daily", created_by=admin_user)
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title")
    records = [crawl.persona, schedule, crawl, snapshot, result]
    paths = [reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk]) for obj in records]
    for index, path in enumerate(paths):
        response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        nodes = fromstring(response.content).find_class("admin-node")
        assert [node.find("div/span").text for node in nodes[:5]] == [
            "Persona",
            "Scheduled Crawl",
            "Crawl Job",
            "Snapshot",
            "Archive Result",
        ]
        assert [node for node in nodes if node.get("aria-current")] == [nodes[index]]
        for i, node in enumerate(nodes[:5]):
            if i <= index:
                assert node.get("href") == (None if i == index else paths[i])
            else:
                assert [link.get("href") for link in node.find_class("ab-item")] == [paths[i]]
                related_url = node.find_class("ab-count")[0].get("href")
                listing = admin_client.get(related_url, HTTP_HOST=ADMIN_TEST_HOST)
                assert listing.status_code == 200
                assert list(listing.context["cl"].queryset.values_list("pk", flat=True)) == [records[i].pk]
        assert [node.find("div/span").text for node in nodes[5:]] == (["Process", "Binary"] if index == 4 else [])

    other = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget")
    page = admin_client.get(paths[3], HTTP_HOST=ADMIN_TEST_HOST)
    previews = fromstring(page.content).find_class("ab-item")
    assert {a.get("href") for a in previews} == {paths[4], reverse("admin:core_archiveresult_change", args=[other.pk])}


class TestCrawlScheduleAdmin:
    @pytest.mark.django_db(transaction=True)
    def test_crawlschedule_change_view_renders_and_saves(self, client, admin_user, crawl):
        from archivebox.crawls.models import CrawlSchedule

        schedule = CrawlSchedule.objects.create(
            label="Nightly crawl",
            notes="",
            schedule="0 0 * * *",
            template=crawl,
            created_by=admin_user,
        )
        client.force_login(admin_user)

        change_url = reverse("admin:crawls_crawlschedule_change", args=[schedule.pk])
        get_response = client.get(change_url, HTTP_HOST=ADMIN_TEST_HOST)

        assert get_response.status_code == 200
        assert b"Schedule Info" in get_response.content
        assert re.search(rb"<h2[^>]*>\s*Crawl Jobs\s*</h2>", get_response.content)
        assert get_response.content.count(b'class="admin-autocomplete"') == 2
        assert b"No Crawl Jobs yet..." not in get_response.content
        assert b"No Snapshots yet..." not in get_response.content

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        previous_mode = getattr(connection, "transaction_mode", None)
        with CaptureQueriesContext(connection) as queries:
            post_response = client.post(
                change_url,
                {
                    "label": "Morning crawl",
                    "notes": "updated",
                    "schedule": "0 8 * * *",
                    "template": str(crawl.pk),
                    "created_by": str(admin_user.pk),
                    "_save": "Save",
                },
                HTTP_HOST=ADMIN_TEST_HOST,
            )
        if connection.vendor == "sqlite":
            assert any(query["sql"] == "BEGIN IMMEDIATE" for query in queries)
            assert getattr(connection, "transaction_mode") == previous_mode

        assert post_response.status_code == 302
        schedule.refresh_from_db()
        assert schedule.label == "Morning crawl"
        assert schedule.notes == "updated"
        assert schedule.schedule == "0 8 * * *"
        assert schedule.is_enabled is False
        assert schedule.template_id == crawl.pk
        assert schedule.created_by_id == admin_user.pk

    def test_crawlschedule_changelist_renders_snapshot_counts(self, client, admin_user, crawl, snapshot):
        from archivebox.crawls.models import CrawlSchedule

        schedule = CrawlSchedule.objects.create(
            label="Daily crawl",
            notes="",
            schedule="0 0 * * *",
            template=crawl,
            created_by=admin_user,
        )
        crawl.schedule = schedule
        crawl.save(update_fields=["schedule"])
        snapshot.crawl = crawl
        snapshot.save(update_fields=["crawl"])

        client.force_login(admin_user)
        url = reverse("admin:crawls_crawlschedule_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"Daily crawl" in response.content
        assert b"# Crawl Jobs" in response.content

    def test_crawlschedule_counts_use_indexed_subqueries(self, admin_client, admin_user):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from archivebox.crawls.models import CrawlSchedule

        expected = {}
        for index in range(3):
            template = Crawl.objects.create(urls=f"https://example.com/schedule/{index}", created_by=admin_user)
            schedule = CrawlSchedule.objects.create(
                label="scheduled-target-needle" if index == 1 else f"Schedule {index}",
                schedule="0 0 * * *",
                template=template,
                created_by=admin_user,
            )
            if index == 0:
                Crawl.objects.filter(pk=template.pk).update(schedule=None)
            else:
                for run in range(index):
                    crawl = Crawl.objects.create(urls=template.urls, schedule=schedule, created_by=admin_user)
                    Snapshot.objects.create(url=f"https://example.com/run/{index}/{run}", crawl=crawl)
                    Snapshot.objects.create(url=f"https://example.com/extra/{index}/{run}", crawl=crawl)
                Snapshot.objects.create(url=f"https://example.com/template/{index}", crawl=template)
            expected[schedule.pk] = (index + 1, 2 * index + 1) if index else (0, 0)

        url = reverse("admin:crawls_crawlschedule_changelist")
        for params in ({}, {"o": "8"}, {"o": "-9"}, {"q": "scheduled-target-needle"}):
            with CaptureQueriesContext(connection) as queries:
                response = admin_client.get(url, params, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            cl = response.context_data["cl"]
            rows = list(cl.result_list)
            assert {row.pk: (row.crawl_count, row.snapshot_count) for row in rows} == {
                pk: counts for pk, counts in expected.items() if not params.get("q") or counts == (2, 3)
            }
            if params.get("o"):
                assert [row.snapshot_count for row in rows] == sorted(
                    (counts[1] for counts in expected.values()),
                    reverse=params["o"].startswith("-"),
                )
            count_queries = [
                query["sql"] for query in queries if query["sql"].startswith("SELECT COUNT(") and '"crawls_crawlschedule"' in query["sql"]
            ]
            assert count_queries
            assert all('"core_snapshot"' not in sql for sql in count_queries)
            if connection.vendor == "sqlite":
                sql, parameters = cl.queryset.query.sql_with_params()
                with connection.cursor() as cursor:
                    plan = list(cursor.execute("EXPLAIN QUERY PLAN " + sql, parameters))
                assert not any("count(DISTINCT)" in str(row) for row in plan)
                assert any("COVERING INDEX" in str(row) and "crawl" in str(row) for row in plan)


def test_crawl_admin_searches_schedule_id(admin_client, admin_user, crawl):
    from archivebox.crawls.models import CrawlSchedule

    schedule = CrawlSchedule.objects.create(template=crawl, schedule="0 0 * * *", created_by=admin_user)
    scheduled_crawl = Crawl.objects.create(urls="https://example.com/scheduled", schedule=schedule, created_by=admin_user)
    Crawl.objects.create(urls="https://example.com/unrelated", created_by=admin_user)

    response = admin_client.get(reverse("admin:crawls_crawl_changelist"), {"q": str(schedule.pk)}, HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    assert {row.pk for row in response.context_data["cl"].result_list} == {crawl.pk, scheduled_crawl.pk}


def test_crawl_admin_change_view_renders_tag_editor_widget(admin_client, crawl):
    response = admin_client.get(
        reverse("admin:crawls_crawl_change", args=[crawl.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert b'name="tags_editor"' in response.content
    assert b"tag-editor-container" in response.content
    assert b"alpha" in response.content
    assert b"beta" in response.content


def test_crawl_admin_recrawl_object_action_is_post_only(admin_client, crawl):
    action_url = reverse("admin:crawls_crawl_actions", kwargs={"pk": crawl.pk, "tool": "recrawl"})

    change_response = admin_client.get(reverse("admin:crawls_crawl_change", args=[crawl.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert change_response.status_code == 200
    assert b'<form method="post"' in change_response.content
    assert action_url.encode() in change_response.content

    before_count = Crawl.objects.count()
    get_response = admin_client.get(action_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert get_response.status_code == 405
    assert Crawl.objects.count() == before_count

    post_response = admin_client.post(action_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert post_response.status_code == 302
    assert Crawl.objects.count() == before_count + 1


def test_crawl_admin_add_view_renders_url_filter_alias_fields(admin_client):
    response = admin_client.get(
        reverse("admin:crawls_crawl_add"),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert b'name="url_filters_allowlist"' in response.content
    assert b'name="url_filters_denylist"' in response.content
    assert b"Same domain only" in response.content
    assert b"Subpaths only" in response.content


def test_crawl_admin_change_view_checks_effective_only_new(client, admin_user):
    crawl = Crawl.objects.create(
        urls="https://example.com",
        config={},
        created_by=admin_user,
    )
    client.force_login(admin_user)
    response = client.get(
        reverse("admin:crawls_crawl_change", args=[crawl.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert b"Effective ONLY_NEW" not in response.content
    assert b'id="id_url_filters_only_new" name="url_filters_only_new" value="1" checked' in response.content


def test_crawl_admin_change_view_derives_url_filter_shortcut_toggles(client, admin_user):
    crawl = Crawl.objects.create(
        urls="https://example.com/docs/page.html",
        config={"URL_ALLOWLIST": r"^https?://example\.com/docs/"},
        created_by=admin_user,
    )
    client.force_login(admin_user)
    response = client.get(
        reverse("admin:crawls_crawl_change", args=[crawl.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert b'id="id_url_filters_same_domain_only" name="url_filters_same_domain_only" value="1" checked' in response.content
    assert b'id="id_url_filters_subpaths_only" name="url_filters_subpaths_only" value="1" checked' in response.content


def test_admin_change_toolbar_uses_single_save_continue_button(admin_client, crawl):
    response = admin_client.get(
        reverse("admin:crawls_crawl_change", args=[crawl.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    toolbars = re.findall(
        r'<div class="admin-toolbar".*?<div class="admin-toolbar-spacer"></div>',
        response.content.decode(),
        flags=re.DOTALL,
    )
    assert toolbars
    for toolbar in toolbars:
        assert 'name="_save"' not in toolbar
        assert 'name="_addanother"' not in toolbar
        assert 'value="Save and continue editing"' not in toolbar
        assert toolbar.count('name="_continue"') == 1
        assert "Save</button>" in toolbar
    assert '<div class="submit-row">' not in response.content.decode()


def test_admin_add_toolbar_hides_save_and_add_another(admin_client):
    response = admin_client.get(
        reverse("admin:crawls_crawl_add"),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    toolbars = re.findall(
        r'<div class="admin-toolbar".*?<div class="admin-toolbar-spacer"></div>',
        response.content.decode(),
        flags=re.DOTALL,
    )
    assert toolbars
    for toolbar in toolbars:
        assert 'name="_addanother"' not in toolbar
        assert 'name="_saveasnew"' not in toolbar
        assert toolbar.count('type="submit"') == 1
    assert '<div class="submit-row">' not in response.content.decode()


def test_crawl_schedule_admin_add_redirects_to_add_page_schedule_field(admin_client):
    response = admin_client.get(reverse("admin:crawls_crawlschedule_add"), HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 302
    assert response["Location"] == "/add/#schedule"


def test_crawl_admin_form_saves_tags_editor_to_tags_str(crawl, admin_user):
    form = CrawlAdminForm(
        data={
            "created_at": crawl.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "urls": crawl.urls,
            "config": '{"CRAWL_MAX_URLS": 3, "CRAWL_MAX_SIZE": 47185920, "CRAWL_TIMEOUT": 120, "SNAPSHOT_MAX_SIZE": 5242880}',
            "max_depth": "0",
            "tags_editor": "alpha, beta, Alpha, gamma",
            "url_filters_allowlist": "example.com\n*.example.com",
            "url_filters_denylist": "static.example.com",
            "persona_id": "",
            "label": "",
            "notes": "",
            "schedule": "",
            "status": crawl.status,
            "retry_at": crawl.retry_at.strftime("%Y-%m-%d %H:%M:%S"),
            "created_by": str(admin_user.pk),
            "num_uses_failed": "0",
            "num_uses_succeeded": "0",
        },
        instance=crawl,
    )

    assert form.is_valid(), form.errors

    updated = form.save()
    updated.refresh_from_db()
    assert updated.tags_str == "alpha,beta,gamma"
    assert updated.config["CRAWL_MAX_URLS"] == 3
    assert updated.config["CRAWL_MAX_SIZE"] == 45 * 1024 * 1024
    assert updated.config["CRAWL_TIMEOUT"] == 120
    assert updated.config["SNAPSHOT_MAX_SIZE"] == 5 * 1024 * 1024
    assert updated.config["URL_ALLOWLIST"] == "example.com\n*.example.com"
    assert updated.config["URL_DENYLIST"] == "static.example.com"


def test_crawl_admin_resume_action_updates_only_status(client, admin_user, crawl):
    crawl.status = Crawl.StatusChoices.SEALED
    crawl.retry_at = None
    crawl.notes = "unsaved-change-guard"
    crawl.save(update_fields=["status", "retry_at", "notes", "modified_at"])

    client.force_login(admin_user)
    response = client.post(
        reverse("admin:crawls_crawl_changelist"),
        data={
            "action": "resume_selected_crawls",
            "_selected_action": str(crawl.pk),
            "index": "0",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert crawl.retry_at is not None
    assert crawl.notes == "unsaved-change-guard"


def test_crawl_admin_resume_action_requeues_paused_children_only(client, admin_user, crawl):
    from archivebox.workers.models import RETRY_AT_MAX

    paused, sealed = crawl.create_snapshots_from_urls()
    Snapshot.objects.filter(pk=sealed.pk).update(status=Snapshot.StatusChoices.SEALED, retry_at=None)
    assert crawl.pause()
    paused.refresh_from_db()
    assert paused.status == Snapshot.StatusChoices.PAUSED
    assert paused.retry_at == RETRY_AT_MAX
    unrelated = Crawl.objects.create(urls="https://archivebox.io/tests/unselected", created_by=admin_user)
    unrelated_snapshot = unrelated.create_snapshots_from_urls()[0]
    assert unrelated.pause()
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:crawls_crawl_changelist"),
        data={"action": "resume_selected_crawls", "_selected_action": str(crawl.pk), "index": "0"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    crawl.refresh_from_db()
    paused.refresh_from_db()
    sealed.refresh_from_db()
    unrelated.refresh_from_db()
    unrelated_snapshot.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert paused.status == Snapshot.StatusChoices.QUEUED
    assert paused.retry_at == crawl.retry_at
    assert sealed.status == Snapshot.StatusChoices.SEALED
    assert sealed.retry_at is None
    assert unrelated.status == Crawl.StatusChoices.PAUSED
    assert unrelated_snapshot.status == Snapshot.StatusChoices.PAUSED
    assert unrelated_snapshot.retry_at == RETRY_AT_MAX


def test_crawl_admin_seal_action_uses_stop_icon(admin_client, crawl):
    response = admin_client.get(reverse("admin:crawls_crawl_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    button = re.search(r'<button[^>]*name="seal_selected_crawls".*?</button>', response.content.decode(), re.S)
    assert button is not None
    assert 'aria-label="Stop"' in button[0]
    assert "<polygon" in button[0] and "<rect" in button[0]


def test_crawl_admin_pause_action_updates_only_crawl_scheduler_row(client, admin_user, crawl):
    snapshots = crawl.create_snapshots_from_urls()
    client.force_login(admin_user)

    response = client.post(
        reverse("admin:crawls_crawl_changelist"),
        data={
            "action": "pause_selected_crawls",
            "_selected_action": str(crawl.pk),
            "index": "0",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.PAUSED
    assert list(Snapshot.objects.filter(pk__in=[snapshot.pk for snapshot in snapshots]).values_list("status", flat=True)) == [
        Snapshot.StatusChoices.QUEUED,
        Snapshot.StatusChoices.QUEUED,
    ]


@pytest.mark.django_db(transaction=True)
def test_crawl_tag_changes_only_apply_to_future_snapshots(crawl, client, api_headers):
    from archivebox.tests.conftest import api_client_request

    snapshots = crawl.create_snapshots_from_urls()
    snapshots[0].save_tags(["alpha", "beta", "keep"])

    response = api_client_request(
        client,
        "patch",
        f"/api/v1/crawls/crawl/{crawl.pk}",
        payload={"tags": ["beta", "gamma"], "update_existing_snapshots": False},
        headers=api_headers,
    )
    assert response.status_code == 200, response.content

    assert set(snapshots[0].tags.values_list("name", flat=True)) == {"alpha", "beta", "keep"}
    assert set(snapshots[1].tags.values_list("name", flat=True)) == {"alpha", "beta"}
    # A long-running worker can still hold the pre-edit Crawl instance.
    created = Snapshot.objects.create(url="https://example.net/future", crawl=crawl)
    assert set(created.tags.values_list("name", flat=True)) == {"beta", "gamma"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source", ["urls", "discovered", "json"])
def test_rediscovery_does_not_reapply_crawl_tag_defaults(crawl, source):
    crawl.max_depth = 1
    crawl.config["ONLY_NEW"] = False
    crawl.save(update_fields=["max_depth", "config"])
    snapshots = crawl.create_snapshots_from_urls()
    original = snapshots[0]
    original.save_tags(["keep"])

    if source == "urls":
        assert crawl.create_snapshots_from_urls() == []
    elif source == "discovered":
        assert crawl.create_discovered_snapshots(None, [{"url": original.url}], depth=0) == []
    else:
        imported = Snapshot.from_json({"url": original.url}, overrides={"crawl": crawl})
        assert imported is not None and imported.pk == original.pk

    assert set(original.tags.values_list("name", flat=True)) == {"keep"}
    assert crawl.snapshot_set.count() == len(snapshots)


@pytest.mark.django_db(transaction=True)
def test_create_snapshots_from_urls_uses_current_crawl_tags_for_stale_crawl_instance(crawl):
    crawl.create_snapshots_from_urls()
    fresh_crawl = Crawl.objects.get(pk=crawl.pk)
    fresh_crawl.tags_str = "midcrawl"
    fresh_crawl.save(update_fields=["tags_str", "modified_at"])

    crawl.urls = f"{crawl.urls}\nhttps://example.net/new"
    created = crawl.create_snapshots_from_urls()

    assert [snapshot.url for snapshot in created] == ["https://example.net/new"]
    assert set(created[0].tags.values_list("name", flat=True)) == {"midcrawl"}


@pytest.mark.django_db(transaction=True)
def test_discovered_snapshots_inherit_current_crawl_tags(crawl):
    crawl.max_depth = 1
    crawl.save(update_fields=["max_depth", "modified_at"])
    parent_snapshot = crawl.create_snapshots_from_urls()[0]
    crawl.tags_str = "midcrawl"
    crawl.save(update_fields=["tags_str", "modified_at"])

    created = crawl.create_discovered_snapshots(
        parent_snapshot,
        [{"url": "https://example.com/child", "tags": "discovered"}],
        depth=1,
    )

    assert [snapshot.url for snapshot in created] == ["https://example.com/child"]
    assert set(created[0].tags.values_list("name", flat=True)) == {"midcrawl", "discovered"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("status", [Snapshot.StatusChoices.QUEUED, Snapshot.StatusChoices.STARTED])
def test_crawl_admin_delete_snapshot_action_removes_snapshot_and_url(client, admin_user, status):
    crawl = Crawl.objects.create(
        urls="https://example.com/remove-me",
        created_by=admin_user,
    )
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://example.com/remove-me",
        status=status,
    )
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "captured.txt").write_text("remove this capture")

    client.force_login(admin_user)
    response = client.post(
        reverse("admin:crawls_crawl_snapshot_delete", args=[crawl.pk, snapshot.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert not Snapshot.objects.filter(pk=snapshot.pk).exists()
    assert list(output_dir.iterdir()) == [output_dir / "DELETED_AT.txt"]

    crawl.refresh_from_db()
    assert "https://example.com/remove-me" not in crawl.urls


@pytest.mark.django_db(transaction=True)
def test_crawl_admin_exclude_domain_action_prunes_urls_and_pending_snapshots(client, admin_user):
    crawl = Crawl.objects.create(
        urls=("https://cdn.example.com/asset.js\nhttps://cdn.example.com/second.js\nhttps://example.com/root"),
        created_by=admin_user,
    )
    queued_snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://cdn.example.com/asset.js",
        status=Snapshot.StatusChoices.QUEUED,
    )
    preserved_snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://example.com/root",
        status=Snapshot.StatusChoices.SEALED,
    )
    removed_dir = queued_snapshot.output_dir
    removed_dir.mkdir(parents=True, exist_ok=True)
    (removed_dir / "captured.txt").write_text("excluded capture")
    preserved_file = preserved_snapshot.output_dir / "captured.txt"
    preserved_file.parent.mkdir(parents=True, exist_ok=True)
    preserved_file.write_text("preserved capture")

    client.force_login(admin_user)
    response = client.post(
        reverse("admin:crawls_crawl_snapshot_exclude_domain", args=[crawl.pk, queued_snapshot.pk]),
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["domain"] == "cdn.example.com"

    crawl.refresh_from_db()
    assert "cdn.example.com" in crawl.get_url_denylist(use_effective_config=False)
    assert "https://cdn.example.com/asset.js" not in crawl.urls
    assert "https://cdn.example.com/second.js" not in crawl.urls
    assert "https://example.com/root" in crawl.urls
    assert not Snapshot.objects.filter(pk=queued_snapshot.pk).exists()
    assert Snapshot.objects.filter(pk=preserved_snapshot.pk).exists()
    assert list(removed_dir.iterdir()) == [removed_dir / "DELETED_AT.txt"]
    assert preserved_file.read_text() == "preserved capture"


def test_snapshot_from_json_preserves_punctuation_in_structured_urls(crawl):
    snapshot = Snapshot.from_json(
        {"url": "https://docs.sweeting.me/s/youtube-favorites)**"},
        overrides={"crawl": crawl},
        queue_for_extraction=False,
    )

    assert snapshot is not None
    assert snapshot.url == "https://docs.sweeting.me/s/youtube-favorites)**"


def test_create_snapshots_from_urls_skips_invalid_and_archivebox_internal_urls(admin_user):
    crawl = Crawl.objects.create(
        urls=("https://example.com/root\nhttp://127.0.0.1:8765/page-001.html\nnot-a-url\nhttp://admin.archivebox.localhost:5797/admin/"),
        created_by=admin_user,
    )

    created = crawl.create_snapshots_from_urls()

    assert [snapshot.url for snapshot in created] == [
        "https://example.com/root",
        "http://127.0.0.1:8765/page-001.html",
    ]
    assert list(crawl.snapshot_set.order_by("created_at").values_list("url", flat=True)) == [
        "https://example.com/root",
        "http://127.0.0.1:8765/page-001.html",
    ]


@pytest.mark.parametrize("port", ["%22application", "65536", "-1"])
def test_discovered_snapshot_invalid_port_does_not_abort_batch(crawl, port):
    crawl.max_depth = 1
    crawl.save(update_fields=["max_depth", "modified_at"])
    parent = crawl.create_snapshots_from_urls()[0]
    valid_url = "https://example.com:8443/linked"

    created = crawl.create_discovered_snapshots(
        parent,
        [{"url": f"https://example.com:{port}/document"}, {"url": valid_url}],
        depth=1,
    )

    assert [snapshot.url for snapshot in created] == [valid_url]
    assert list(crawl.snapshot_set.filter(depth=1).values_list("url", flat=True)) == [valid_url]


def test_crawl_stop_reason_reports_no_viable_urls_for_sealed_empty_crawl(admin_user):
    crawl = Crawl.objects.create(
        urls="https://example.com/already-known",
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
        created_by=admin_user,
    )

    assert crawl.stop_reason() == "no_viable_urls"


def test_crawl_stop_reason_reports_done_for_sealed_crawl_with_all_snapshots_sealed(admin_user):
    crawl = Crawl.objects.create(
        urls="https://example.com/done",
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
        created_by=admin_user,
    )
    Snapshot.objects.create(
        url="https://example.com/done",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        timestamp="1700000000.010",
    )

    assert crawl.stop_reason() == "done"


def test_crawl_stop_reason_reports_paused_for_paused_crawl(admin_user):
    crawl = Crawl.objects.create(
        urls="https://example.com/paused",
        status=Crawl.StatusChoices.PAUSED,
        created_by=admin_user,
    )

    assert crawl.stop_reason() == "paused"


@pytest.mark.django_db(transaction=True)
def test_crawl_admin_resume_toolbar_browser(admin_user, crawl, live_server, browser_runtime, tmp_path):
    import json
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    snapshots = crawl.create_snapshots_from_urls()
    assert crawl.pause()
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    origin = f"http://admin.archivebox.localhost:{port}"
    change_url = origin + reverse("admin:crawls_crawl_change", args=[crawl.pk])
    timings = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.goto(f"{origin}/admin/login/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.locator('input[type="submit"]').click()
            page.wait_for_url(f"{origin}/admin/")
            response = page.goto(change_url)
            assert response is not None and response.status == 200
            timings["paused_get"] = response.request.timing
            # Live Progress also has a per-row "Resume crawl …" control.
            resume = page.get_by_role("button", name="Resume", exact=True)
            expect(resume).to_be_visible()
            page.screenshot(path=str(tmp_path / "paused.png"))
            with page.expect_response(lambda response: response.request.method == "POST") as resume_post:
                with page.expect_navigation() as resumed_response:
                    resume.click()
            timings["resume_post"] = resume_post.value.request.timing
            assert resume_post.value.status == 302
            assert resumed_response.value is not None and resumed_response.value.status == 200
            expect(page.locator(".messagelist")).to_contain_text("Resumed 1 crawl")
            response = page.goto(change_url)
            assert response is not None and response.status == 200
            timings["resumed_get"] = response.request.timing
            expect(page.get_by_role("button", name="Pause", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Resume", exact=True)).to_have_count(0)
            page.screenshot(path=str(tmp_path / "resumed.png"))
        finally:
            browser.close()
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert set(Snapshot.objects.filter(pk__in=[snapshot.pk for snapshot in snapshots]).values_list("status", flat=True)) == {
        Snapshot.StatusChoices.QUEUED,
    }
    (tmp_path / "timings.json").write_text(json.dumps(timings, indent=2))
    print(f"Browser evidence: {tmp_path}")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("surface", "alone"), [("crawl", False), ("snapshot", False), ("snapshot", True)])
def test_visibility_menu_keeps_shared_icons_after_saving(
    live_server,
    browser_runtime,
    admin_user,
    crawl,
    snapshot,
    settings,
    surface,
    alone,
):
    from lxml.html import fromstring
    from playwright.sync_api import expect, sync_playwright
    from archivebox.config.common import get_config
    from archivebox.core.permissions import render_permission_icon

    settings.CONFIG = get_config(overrides={"BASE_URL": live_server.url, "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"})
    set_machine_config(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    iris = folder = None
    # The system account may already exist in the test collection.
    if alone:
        type(admin_user).objects.exclude(pk=admin_user.pk).update(is_active=False)
    elif surface == "snapshot":
        from archivebox.core.models import Folder

        type(admin_user).objects.create_user(username="maya")
        iris = type(admin_user).objects.create_user(username="iris", is_staff=True)
        folder = Folder.objects.create(name="Research", created_by=admin_user)
        folder.editors.add(iris)
        snapshot.folder = folder
        snapshot.save(update_fields=["folder"])
        snapshot.shared_with.add(iris)
    if surface == "crawl":
        other = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user)
        Snapshot.objects.create(crawl=other, url=other.urls)
    obj = crawl if surface == "crawl" else snapshot
    route = "crawls_crawl" if surface == "crawl" else "core_snapshot"
    permissions_url = reverse(f"admin:{route}_set_permissions", args=[obj.pk])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1920, "height": 1000})
        page.goto(f"{live_server.url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(live_server.url + reverse(f"admin:{route}_changelist"))
        wrapper = page.locator(f'.snapshot-permissions-quick[data-permissions-url="{permissions_url}"]')
        button = wrapper.locator(".snapshot-permissions-button")
        expect(page.locator("template[data-snapshot-permissions-menu]")).to_have_count(1)
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        for permission in ("unlisted", "private", "public"):
            button.click()
            choice = wrapper.locator(f'.snapshot-permissions-menu-item[data-permissions="{permission}"]')
            expect(choice).to_have_role("menuitemradio")
            name = "Crawl example.com" if surface == "crawl" else snapshot.url
            expect(wrapper.locator(".abx-share-heading")).to_have_text(f"Share: {name}")
            expect(wrapper.locator(".abx-share-heading > span svg")).to_be_visible()
            if surface == "crawl":
                expect(wrapper.locator(".snapshot-owner")).to_contain_text(admin_user.username)
                expect(wrapper.get_by_label("Add person")).to_have_count(0)
                expect(wrapper.locator(".snapshot-permissions-menu-item small")).to_have_text(
                    ["Show in public index", "Anyone with the link", "Owner only"],
                )
                edit = wrapper.get_by_role("link", name="Edit individual snapshot permissions")
                expect(edit).to_be_visible()
                assert edit.evaluate("a => a.href") == wrapper.get_by_label("Share URL").input_value()
                href = edit.get_attribute("href")
                assert href and f"crawl={crawl.pk}" in href
            if surface == "snapshot":
                if alone:
                    expect(wrapper.get_by_role("menuitemradio", name="Private")).to_contain_text("Owner only")
                    expect(wrapper.get_by_label("Add person")).to_have_count(0)
                else:
                    expect(wrapper.get_by_label("Add person")).to_be_visible()
                    role = wrapper.get_by_label("Access for iris")
                    expect(role).to_have_value("write")
                    if permission == "unlisted":
                        expect(role.locator('option[value="remove"]')).to_have_text("Remove direct access")
                        with page.expect_response(
                            lambda response: permissions_url in response.url and response.request.method == "POST",
                        ) as removed:
                            role.select_option("remove")
                            wrapper.locator("[data-share-save]").click()
                        if "review" in removed.value.json():
                            wrapper.get_by_role("checkbox").check()
                            wrapper.get_by_role("button", name="Share anyway").click()
                        assert removed.value.ok
                    # The control also disables during the POST. Only the new row lacks the direct grant.
                    expect(role.locator('option[value="remove"]')).to_have_count(0)
                    expect(role).to_be_disabled()
                    expect(wrapper.get_by_role("button", name="Inherited from Research")).to_be_visible()
                    expect(wrapper.locator(".snapshot-permissions-menu-item small")).to_have_text(
                        ["Show in public index", "Anyone with the link", "Only the users below"],
                    )
            expected_path = fromstring(str(render_permission_icon(permission))).xpath(".//path/@d")[0]
            expect(choice.locator("svg path")).to_have_attribute("d", expected_path)
            with page.expect_response(lambda response: permissions_url in response.url and response.request.method == "POST") as saved:
                choice.click()
                wrapper.locator("[data-share-save]").click()
            if "review" in saved.value.json():
                wrapper.get_by_role("checkbox").check()
                wrapper.get_by_role("button", name="Share anyway").click()
            assert saved.value.ok
            expect(wrapper).to_have_attribute("data-current-permissions", permission)
            expect(button.locator("svg path")).to_have_attribute("d", expected_path)
            expect(button).to_have_attribute("aria-label", f"Change {surface} permissions: {permission.title()}")
            if surface == "snapshot":
                link = wrapper.get_by_role("textbox", name="Share URL")
                if permission == "private":
                    expect(link).to_be_hidden()
                else:
                    expect(link).to_be_visible()
                    assert link.input_value() == wrapper.locator("xpath=ancestor::tr").locator(".snapshot-title-detail-hitbox").evaluate(
                        "a => a.href",
                    )
                    expect(wrapper.get_by_role("button", name="Copy link")).to_be_visible()
            page.reload()
            expect(button.locator("svg path")).to_have_attribute("d", expected_path)
        if surface == "crawl":
            button.click()
            wrapper.get_by_role("link", name="Edit individual snapshot permissions").click()
            rows = page.locator("#result_list tbody tr")
            expect(rows).to_have_count(1)
            expect(rows.locator(".snapshot-permissions-quick")).to_have_attribute(
                "data-permissions-url",
                reverse("admin:core_snapshot_set_permissions", args=[snapshot.pk]),
            )
            rows.locator(".snapshot-permissions-button").click()
            expect(rows.locator(".abx-share-heading")).to_have_text(f"Share: {snapshot.url}")
        browser.close()
    if surface == "snapshot" and not alone:
        assert iris is not None and folder is not None
        assert not snapshot.shared_with.filter(pk=iris.pk).exists()
        assert folder.editors.filter(pk=iris.pk).exists()
    obj.refresh_from_db()
    assert obj.permissions == "public"


def test_crawl_admin_prioritizes_running_before_pagination(admin_client, admin_user):
    from datetime import timedelta

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    now = timezone.now()
    labels = ("running-new", "running-old", "queued", "paused")
    states = (Crawl.StatusChoices.STARTED, Crawl.StatusChoices.STARTED, Crawl.StatusChoices.QUEUED, Crawl.StatusChoices.PAUSED)
    seeded = [
        Crawl(
            urls=f"https://example.com/{label}",
            label=f"priority-test {label}",
            status=state,
            created_at=now - timedelta(days=days),
            created_by=admin_user,
        )
        for label, state, days in zip(labels, states, (1, 2, 0, 0), strict=True)
    ]
    older = [
        Crawl(
            urls=f"https://example.com/sealed-{i}",
            label=f"priority-test sealed-{i}",
            status=Crawl.StatusChoices.SEALED,
            created_at=now - timedelta(days=3),
            created_by=admin_user,
        )
        for i in range(50)
    ]
    Crawl.objects.bulk_create([*seeded, *older])
    url = reverse("admin:crawls_crawl_changelist")
    # Old sortable links cannot undo the running-first/newest-first contract.
    with CaptureQueriesContext(connection) as queries:
        first = admin_client.get(url, {"q": "priority-test", "o": "3"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    first_list = first.context["cl"]
    assert list(first_list.list_display[:6]) == [
        "action_checkbox",
        "created_at_display",
        "owner",
        "crawl_label",
        "permissions_badge",
        "num_total_snapshots",
    ]
    content = first.content.decode()
    assert "column-short_id" not in content
    assert 'class="snapshot-created-at__time"' in content
    assert f'data-crawl-name="{seeded[0].label}">{seeded[0].label}</span>' in content
    assert reverse("admin:crawls_crawl_change", args=[seeded[0].pk]) in content
    assert first_list.list_display.index("num_total_snapshots") + 1 == first_list.list_display.index("depth")
    assert "num_archived_snapshots" not in first_list.list_display
    actual = [row.pk for row in first_list.result_list]
    expected = (
        [row.pk for row in seeded[:2]]
        + sorted((row.pk for row in seeded[2:]), reverse=True)
        + sorted((row.pk for row in older), reverse=True)
    )
    assert actual == expected[:50]
    # Snapshot totals on this page must not issue a separate query per Crawl.
    count_queries = [query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"] and "GROUP BY" in query["sql"]]
    assert len(count_queries) == 1

    second = admin_client.get(url, {"q": "priority-test", "p": 2}, HTTP_HOST=ADMIN_TEST_HOST)
    assert [row.pk for row in second.context["cl"].result_list] == expected[50:]
    filtered = admin_client.get(url, {"q": "priority-test", "status__exact": Crawl.StatusChoices.QUEUED}, HTTP_HOST=ADMIN_TEST_HOST)
    assert [row.pk for row in filtered.context["cl"].result_list] == [seeded[2].pk]


@pytest.mark.parametrize(
    ("crawl_status", "snapshot_statuses", "reason", "can_resume"),
    [
        ("sealed", ("sealed",), "sealed", True),
        ("sealed", ("sealed", "queued"), "sealed", True),
        ("sealed", (), "no_viable_urls", True),
        ("paused", ("paused",), "paused", True),
        ("started", ("started",), "crawl_timeout", False),
    ],
    ids=["sealed", "partial-seal", "empty", "paused", "active-cap"],
)
def test_crawl_admin_stop_reason_uses_current_limits_only_for_active_states(
    admin_client,
    admin_user,
    crawl_status,
    snapshot_statuses,
    reason,
    can_resume,
):
    from datetime import timedelta

    from django.utils import timezone

    origin = "https://news.ycombinator.com"
    snapshot_at = timezone.now() - timedelta(days=2)
    urls = [f"{origin}/{page}" for page in ("news", "newest")]
    crawl = Crawl.objects.create(
        urls="\n".join(urls),
        config={"CRAWL_TIMEOUT": 86400},
        status=crawl_status,
        retry_at=None if crawl_status == Crawl.StatusChoices.SEALED else timezone.now(),
        created_by=admin_user,
    )
    for url, status in zip(urls, snapshot_statuses, strict=False):
        Snapshot.objects.create(
            crawl=crawl,
            url=url,
            status=status,
            created_at=snapshot_at,
            retry_at=None if status == Snapshot.StatusChoices.SEALED else timezone.now(),
        )

    def get_change_page(expected_reason, expected_resume):
        response = admin_client.get(crawl.admin_change_url, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert response.context["crawl_stop_reason"] == expected_reason
        body = response.content.decode()
        assert re.search(rf"Stop reason:\s*<strong>{expected_reason}</strong>", body)
        assert ('name="action" value="resume_selected_crawls"' in body) == expected_resume
        assert crawl.snapshot_set.count() == len(snapshot_statuses)
        assert crawl.snapshot_set.filter(status=Snapshot.StatusChoices.SEALED).count() == snapshot_statuses.count("sealed")

    if snapshot_statuses:
        assert crawl.limit_stop_reason() == "crawl_timeout"
    get_change_page(reason, can_resume)

    if crawl_status == Crawl.StatusChoices.SEALED and snapshot_statuses == ("sealed",):
        response = admin_client.post(
            reverse("admin:crawls_crawl_changelist"),
            {"action": "resume_selected_crawls", "_selected_action": str(crawl.pk), "index": "0"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302
        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at is not None
        assert crawl.limit_stop_reason() == "crawl_timeout"
        get_change_page("crawl_timeout", False)


def test_crawl_admin_stop_reasons_do_not_query_per_row(admin_client, admin_user):
    from datetime import timedelta

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    url = reverse("admin:crawls_crawl_changelist")

    def create_sealed_crawl(label, **config):
        crawl = Crawl.objects.create(
            urls=f"https://example.com/{label}",
            label=f"stop-reason {label}",
            status=Crawl.StatusChoices.SEALED,
            created_by=admin_user,
            config=config,
        )
        Snapshot.objects.create(url=f"https://example.com/{label}", crawl=crawl, status=Snapshot.StatusChoices.SEALED)
        return crawl

    def get_changelist():
        with CaptureQueriesContext(connection) as queries:
            response = admin_client.get(url, {"q": "stop-reason"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        return response, len(queries)

    timed_out = create_sealed_crawl("timeout", CRAWL_TIMEOUT=1)
    Snapshot.objects.filter(crawl=timed_out).update(created_at=timezone.now() - timedelta(seconds=2))
    too_big = create_sealed_crawl("size", CRAWL_MAX_SIZE=16)
    Snapshot.objects.filter(crawl=too_big).update(output_size=32)
    get_changelist()
    _response, num_queries = get_changelist()

    for i in range(10):
        create_sealed_crawl(f"done-{i}")
    response, num_queries_more_rows = get_changelist()

    # Rendering status and counts for another ten sealed crawls must not
    # fetch additional limits or Snapshot stats per row.
    assert num_queries_more_rows == num_queries
    content = response.content.decode()
    assert content.count('class="crawl-status crawl-status--sealed"') == 12
    assert content.count("Resume crawl. Stop reason: sealed") == 12
    assert "crawl-status-reason--crawl_timeout" not in content
    assert "crawl-status-reason--crawl_max_size" not in content
    assert "crawl-status-reason--done" not in content


def test_crawl_job_display_names_preserve_admin_routes(admin_client):
    from django.apps import apps

    from archivebox.crawls.models import CrawlSchedule

    assert Crawl._meta.verbose_name == "Crawl Job"
    assert Crawl._meta.verbose_name_plural == "Crawl Jobs"
    assert Crawl._meta.label == "crawls.Crawl"
    assert Crawl._meta.db_table == "crawls_crawl"
    assert CrawlSchedule._meta.verbose_name_plural == "Scheduled Crawls"
    assert apps.get_app_config("crawls").verbose_name == "Crawl Jobs"

    admin_url = reverse("admin:index")
    list_url = reverse("admin:crawls_crawl_changelist")
    schedule_url = reverse("admin:crawls_crawlschedule_changelist")
    assert list_url == "/admin/crawls/crawl/"
    assert schedule_url == "/admin/crawls/crawlschedule/"

    dashboard = admin_client.get(admin_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert dashboard.status_code == 200
    assert re.search(rb'class="abx-admin-card__title">\s*Crawl Jobs\s*</strong>', dashboard.content)
    assert re.search(rb'class="abx-admin-card__title">\s*Scheduled Crawls\s*</strong>', dashboard.content)

    crawl_list = admin_client.get(list_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert crawl_list.status_code == 200
    assert crawl_list.context_data["title"] == "Select Crawl Job to change"

    schedule_list = admin_client.get(schedule_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert schedule_list.status_code == 200
    assert schedule_list.context_data["title"] == "Select Scheduled Crawl to change"


def test_schedule_page_only_hydrates_displayed_snapshots(admin_client, admin_user, crawl):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from lxml.html import fromstring

    from archivebox.crawls.models import CrawlSchedule

    schedule = CrawlSchedule.objects.create(template=crawl, created_by=admin_user, schedule="@daily")
    Snapshot.objects.bulk_create(
        [
            Snapshot(crawl=crawl, title=f"Guide {i}", url=f"https://docs.python.org/3/library/{i}.html", timestamp=str(1900000000 + i))
            for i in range(51)
        ],
    )
    url = reverse("admin:crawls_crawlschedule_change", args=[schedule.pk])
    with CaptureQueriesContext(connection) as queries:
        first = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    panel = fromstring(first.content).xpath("//*[@data-crawl-snapshots-list]")[0]
    assert panel.xpath('.//input[@type="search"]/@aria-label') == ["Filter snapshots by title, URL, or ID"]
    assert panel.xpath(".//select/@aria-label") == ["Snapshot status"]
    assert panel.xpath('.//table[@aria-label="Snapshots"]')
    assert len(panel.xpath(".//tbody/tr")) == 50
    assert not panel.xpath(".//a[img][not(@aria-label)] | .//img[not(@alt)]")
    assert b"schedule_snapshots_page=2" in first.content
    assert not any(q["sql"].startswith("SELECT COUNT(") and 'FROM "core_snapshot"' in q["sql"] for q in queries)
    second = admin_client.get(url, {"schedule_snapshots_page": "2"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert second.status_code == 200
    assert b"51-51 of 51" in second.content and b"schedule_snapshots_page=1" in second.content
    assert b"schedule_snapshots_page=3" not in second.content
    stale = admin_client.get(url, {"schedule_snapshots_page": "999"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert stale.status_code == 200
    assert b"51-51 of 51" in stale.content
    filtered = admin_client.get(url, {"schedule_snapshots_q": "Guide 42"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert filtered.status_code == 200
    assert b"1-1 of 1" in filtered.content and b"schedule_snapshots_page=2" not in filtered.content


@pytest.mark.django_db(transaction=True)
def test_share_persona_review(live_server, browser_runtime, admin_user, settings):
    from concurrent.futures import ThreadPoolExecutor
    from playwright.sync_api import expect, sync_playwright
    from archivebox.config.common import get_config
    from archivebox.core.models import Folder
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona
    from archivebox.tests.conftest import set_persona_cookies

    config = {"BASE_URL": live_server.url, "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"}
    settings.CONFIG = get_config(overrides=config)
    machine = Machine.current()
    machine.config = {**(machine.config or {}), **config}
    machine.save(update_fields=["config"])
    admin_user.username = "librarian"
    admin_user.save(update_fields=["username"])
    maya = type(admin_user).objects.create_user(username="maya", is_staff=True)
    iris = type(admin_user).objects.create_user(username="iris")
    folder = Folder.objects.create(name="Research", created_by=admin_user, permissions="private")
    urls = []
    for name, domains in [
        ("Research Library", ["www.google.co.uk", "news.google.co.uk", "www.loc.gov", "www.jstor.org"]),
        ("Socials Only", ["www.reddit.com", "reddit.com", "bsky.app", "x.com", "www.facebook.com", "www.instagram.com"]),
        ("Anonymous", ["www.wikipedia.org", "archive.org", "www.nasa.gov"]),
        ("News", ["news.ycombinator.com"]),
    ]:
        persona = Persona.get_or_create_named(name, defaults={"created_by": admin_user})
        sources = [f"https://{domain}/" for domain in domains]
        urls.extend(sources)
        crawl = Crawl.objects.create(
            urls="\n".join(sources),
            persona=persona,
            created_by=admin_user,
            folder=folder,
            config={"PERMISSIONS": "private"},
        )
        if name != "Anonymous":
            set_persona_cookies(crawl, *domains)
        for url in sources:
            Snapshot.objects.create(crawl=crawl, url=url, folder=folder, config={"PERMISSIONS": "private"})
    with ThreadPoolExecutor(1) as pool, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.goto(f"{live_server.url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(live_server.url + reverse("admin:core_folder_change", args=[folder.pk]))
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/set-permissions/") else None)
        page.locator('[data-change-share="folders"]').click()
        menu = page.locator(".snapshot-permissions-menu:popover-open")
        save = menu.get_by_role("button", name="Save", exact=True)
        expect(save).to_be_hidden()
        menu.get_by_role("menuitemradio", name="Public").click()
        expect(save).to_be_visible()
        menu.get_by_role("menuitemradio", name="Private").click()
        expect(save).to_be_hidden()
        menu.get_by_label("Add person").select_option(label="iris")
        menu.get_by_label("Access for iris").select_option("remove")
        expect(save).to_be_hidden()
        menu.get_by_label("Add person").select_option(label="maya")
        menu.get_by_label("Access for maya").select_option("write")
        menu.get_by_label("Add person").select_option(label="iris")
        expect(menu.get_by_text("Share with these users?")).to_be_hidden()
        assert not posts
        assert not pool.submit(lambda: folder.editors.exists() or folder.shared_with.exists()).result()
        save.click()
        expect(menu.get_by_text("Share with these users?")).to_be_visible()
        assert len(posts) == 1
        assert not pool.submit(lambda: folder.editors.exists() or folder.shared_with.exists()).result()
        expect(menu.locator(".share-persona").first).to_contain_text("Anonymous")
        expect(menu.get_by_text("google.co.uk", exact=True)).to_have_count(1)
        expect(menu.get_by_text("Dangerous to share")).to_have_count(3)
        domains = menu.locator(".share-persona", has_text="Socials Only").locator(".share-domains")
        expect(domains.locator("span")).to_have_count(4)
        domains.get_by_role("button", name="+1 more").click()
        expect(domains.locator("span")).to_have_count(5)
        domains.get_by_role("button", name="Show less").click()
        expect(domains.locator("span")).to_have_count(4)
        expect(menu.get_by_role("button", name="Share anyway")).to_be_disabled()
        page.set_viewport_size({"width": 390, "height": 844})
        expect(menu.get_by_role("button", name="Cancel share")).to_be_in_viewport()
        assert menu.evaluate("el => el.scrollWidth <= el.clientWidth")
        menu.get_by_role("button", name="Next personas").click()
        expect(menu.locator(".share-pages")).to_contain_text("4 of 4")
        page.set_viewport_size({"width": 375, "height": 812})
        expect(menu.locator(".share-persona:visible")).to_have_count(1)
        page.set_viewport_size({"width": 1440, "height": 960})
        expect(menu.locator(".share-persona:visible")).to_have_count(4)
        menu.get_by_role("button", name="Back").click()
        expect(save).to_be_focused()
        expect(menu.get_by_label("Access for maya")).to_have_value("write")
        save.click()
        menu.get_by_role("checkbox").check()
        menu.get_by_role("button", name="Share anyway").click()
        expect(menu.get_by_label("Access for maya")).to_be_visible()
        assert pool.submit(lambda: folder.editors.filter(pk=maya.pk).exists() and folder.shared_with.filter(pk=iris.pk).exists()).result()
        menu.get_by_label("Access for iris").select_option("remove")
        save.click()
        expect(menu.get_by_text("Share with these users?")).to_be_visible()
        menu.get_by_role("button", name="Back").click()
        menu.get_by_label("Access for maya").select_option("remove")
        save.click()
        expect(menu.get_by_label("Access for maya")).to_have_count(0)
        assert not pool.submit(lambda: folder.editors.exists() or folder.shared_with.exists()).result()
        menu.get_by_label("Owner", exact=True).select_option(label="maya")
        save.click()
        expect(menu.get_by_text("New owner")).to_be_visible()
        menu.get_by_role("button", name="Re-Archive this content as an Anonymous user").click()
        page.wait_for_url("**/admin/crawls/crawl/*/change/")
        expect(menu).to_have_count(0)
        browser.close()
    folder.refresh_from_db()
    assert not folder.owner_id
    queued = Crawl.objects.get(tags_str="anonymized")
    assert queued.persona and queued.persona.name == "Anonymous" and queued.created_by == admin_user
    assert queued.status == Crawl.StatusChoices.QUEUED and queued.folder_id is None
    assert Snapshot.objects.filter(folder=folder, permissions="private").count() == len(urls)
    assert set(queued.get_urls_list()) == set(urls)
    assert queued.config["ONLY_NEW"] is False
    assert queued.config["CRAWL_MAX_URLS"] == len(urls)
    assert queued.max_depth == 0
