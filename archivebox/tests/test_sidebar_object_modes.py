"""Exercise object sidebar modes through the native Snapshot library UI."""

from archivebox.tests import require
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import pytest
from django.urls import reverse
from django.utils import timezone

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl, CrawlSchedule
from archivebox.importers.catalog import get_importer_providers, get_importers
from archivebox.importers.models import ImporterRun, ImporterSource
from archivebox.personas.models import Persona
from archivebox.tests.conftest import browser_loopback_get, set_machine_config
from archivebox.tests.test_snapshot_exports import exported_body_ids


@pytest.mark.django_db(transaction=True)
def test_snapshot_object_sidebar_modes_in_browser(live_server, admin_user, browser_runtime, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.sidebar import INITIAL_FOLDER_PAGE_SIZE
    from archivebox.core.sidebar_importers import CUSTOM_AI_FAMILY

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}", PUBLIC_INDEX=True)

    def new_crawl(**kwargs):
        return Crawl.objects.create(created_by=admin_user, urls="https://example.test/", **kwargs)

    def new_snapshot(crawl, slug, title):
        return Snapshot.objects.create(crawl=crawl, url=f"https://example.test/{slug}", title=title, config={"PERMISSIONS": "public"})

    persona = Persona.objects.create(name="Collection research", created_by=admin_user, config={"PERMISSIONS": "private"})
    persona_crawl = new_crawl(persona=persona)
    persona_snapshot = new_snapshot(persona_crawl, "persona-match", "Collection Needle")
    new_snapshot(persona_crawl, "persona-unmatched", "Different topic")
    new_snapshot(new_crawl(), "other-persona", "Collection Needle")

    provider = next(row for row in get_importer_providers(get_importers()) if row["definition"].plugin == "importer_rss")
    definition = provider["definition"]
    importer = ImporterSource.objects.create(
        created_by=admin_user,
        name="Saved feed for sidebar",
        plugin=definition.plugin,
        feed=definition.feed,
    )
    imported_crawl = new_crawl()
    imported_snapshot = new_snapshot(imported_crawl, "imported-match", "Collection Needle")
    Snapshot.objects.filter(pk=imported_snapshot.pk).update(output_size=1024)
    ImporterRun.objects.create(source=importer, crawl=imported_crawl, status=ImporterRun.Status.SUCCEEDED)
    family_id = f"importer-family:{definition.plugin}:{definition.feed}"

    first_run = new_crawl(label="Crawl: Collection monitoring", created_at=timezone.now() - timedelta(days=5))
    schedule = CrawlSchedule.objects.create(created_by=admin_user, label="Collection monitoring", template=first_run, schedule="@daily")
    first_run_snapshot = new_snapshot(first_run, "first-run", "Collection Needle")
    now = timezone.now()
    later_runs = Crawl.objects.bulk_create(
        [
            Crawl(created_by=admin_user, urls="https://example.test/", schedule=schedule, created_at=now + timedelta(minutes=number))
            for number in range(INITIAL_FOLDER_PAGE_SIZE + 1)
        ],
    )
    related_snapshot = new_snapshot(later_runs[-1], "later-run", "Collection Needle")

    origin = live_server.url.replace("localhost", "admin.archivebox.localhost")
    base = reverse("admin:core_snapshot_changelist")
    search = "title:Needle"
    view = f"{base}?{urlencode({'q': search})}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{origin}/admin/login/?next={base}")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(origin + view)
        sidebar = page.locator("#folder-sidebar")
        expect(sidebar).to_be_visible()
        page.locator(".action-select").first.check()
        page.set_viewport_size({"width": 640, "height": 900})
        buttons = page.locator(".action-buttons .button").evaluate_all(
            "buttons => buttons.map(button => button.getBoundingClientRect().toJSON()).filter(box => box.width && box.height)",
        )
        assert len(buttons) == 5
        assert len({(box["width"], box["height"], box["y"]) for box in buttons}) == 1
        # The compact selection row tracks the height of the mobile search toolbar.
        assert buttons[0]["height"] == 36
        assert buttons[0]["left"] == 0
        assert buttons[-1]["right"] == 640
        assert all(left["right"] == right["left"] for left, right in zip(buttons, buttons[1:]))
        page.screenshot(path=str(tmp_path / "snapshot-mobile-actions.png"))
        page.locator(".action-select").first.uncheck()
        page.set_viewport_size({"width": 1440, "height": 900})

        def choose(label, mode):
            sidebar.get_by_role("button", name="Choose sidebar view").click()
            sidebar.get_by_role("menuitem", name=label, exact=True).click()
            expect(sidebar).to_have_attribute("data-mode", mode)
            assert parse_qs(urlsplit(page.url).query)["q"] == [search]

        def row(pk):
            return sidebar.locator(f'.library-object-row[data-folder-id="{pk}"]')

        def sort_by(label, value):
            sidebar.locator(".library-sort-toggle").click()
            menu = sidebar.locator("#library-sort-menu")
            expect(menu.get_by_role("menuitemradio")).to_have_count(4)
            menu.get_by_role("menuitemradio", name=label, exact=True).click()
            if value == "count":
                assert "sidebar_sort" not in parse_qs(urlsplit(page.url).query)
            else:
                expect(page).to_have_url(re.compile(r"sidebar_sort=" + value))
            assert parse_qs(urlsplit(page.url).query)["q"] == [search]

        def action_menu(entry):
            # The first progress response can reveal a strip taller than a
            # sidebar row. Let it settle before placing the pointer on the row
            # so the hover actions stay under the pointer until the click.
            expect(page.locator("#metric-status[aria-label]")).to_have_count(1)
            entry.hover()
            entry.get_by_role("button", name="Actions for", exact=False).click()
            return entry.locator(".folder-menu:popover-open")

        def select(entry, parameter, pk, expected_snapshots):
            label = entry.locator("a.library-link").get_attribute("title")
            # Both the copied view and the shortcut to individual permissions
            # must keep the active search, including for lazy-loaded children.
            action_menu(entry).get_by_role("menuitem", name="Share", exact=True).click()
            share = page.get_by_role("dialog", name="Share")
            kind = {"crawl_schedule": "Scheduled Crawl", "crawl_date": "Crawl Date"}.get(parameter, parameter.title())
            expect(share.locator(".abx-share-heading")).to_have_text(f"Share: {kind} {label}")
            expect(share.locator(".abx-share-heading circle")).to_have_count(1)
            target = entry.locator("a.library-link").evaluate("link => link.href")
            expect(share.get_by_label("Share URL")).to_have_value(target)
            expect(share.get_by_role("link", name="Edit individual snapshot permissions")).to_have_attribute("href", target)
            expect(share.get_by_label("Add person")).to_have_count(0)
            page.keyboard.press("Escape")
            name = f"{parameter}_label"
            entry.locator("a.library-link").click()
            expect(sidebar.locator(f'.library-object-row[data-folder-id="{pk}"] a[aria-current="page"]')).to_be_visible()
            query = parse_qs(urlsplit(page.url).query)
            assert query[parameter] == [str(pk)] and query["q"] == [search]
            assert query[name] == [label]
            footer = sidebar.locator(".folder-actions")
            footer.get_by_role("button", name="Export", exact=True).click()
            menu = footer.get_by_role("menu", name="Export current view")
            csv_path = menu.get_by_role("menuitem", name="CSV", exact=True).get_attribute("href")
            csv_query = parse_qs(urlsplit(require(csv_path)).query)
            assert name not in csv_query
            assert csv_query[parameter] == [str(pk)] and csv_query["q"] == [search]
            exported = browser_loopback_get(page, urljoin(page.url, csv_path))
            assert exported.ok
            assert exported_body_ids(exported.content, "csv") == {str(snapshot.pk) for snapshot in expected_snapshots}
            page.keyboard.press("Escape")

        def check_snapshot_deletion(pk, parameter, expected):
            previous = page.url
            menu = action_menu(row(pk))
            link = menu.get_by_role("menuitem", name="Delete Snapshots", exact=True)
            href = urlsplit(require(link.get_attribute("href")))
            assert href.fragment == "delete-snapshots"
            params = parse_qs(href.query)
            assert params[parameter] == [str(pk)] and params["q"] == [search]
            link.click()
            expect(page.get_by_role("button", name="Yes, queue deletion")).to_be_visible()
            assert set(page.locator("#content ul li").all_text_contents()) == {snapshot.url for snapshot in expected}
            page.goto(previous)

        choose("Personas", "personas")
        sort_by("Total size", "size")
        sort_by("Most snapshots", "count")
        add_persona = sidebar.get_by_role("link", name="Add Persona", exact=True)
        expect(add_persona).to_have_attribute("href", reverse("admin:personas_persona_add"))
        sidebar.get_by_role("button", name="Find a persona").click()
        sidebar.get_by_role("searchbox", name="Find a persona").fill(persona.name)
        expect(sidebar.locator(".library-object-row")).to_have_count(1)
        menu = action_menu(row(persona.pk))
        expect(menu.get_by_role("menuitem", name="Edit", exact=True)).to_have_attribute(
            "href",
            reverse("admin:personas_persona_change", args=[persona.pk]),
        )
        page.keyboard.press("Escape")
        select(row(persona.pk), "persona", persona.pk, [persona_snapshot])
        check_snapshot_deletion(persona.pk, "persona", [persona_snapshot])
        action_menu(row(persona.pk)).get_by_role("menuitem", name="Delete Persona").click()
        assert urlsplit(page.url).path == reverse("admin:personas_persona_delete", args=[persona.pk])
        expect(page.locator('form[method="post"] input[name="post"]')).to_have_count(1)
        page.goto(origin + view)

        choose("Importers", "importers")
        sidebar.get_by_role("button", name="New importer", exact=True).click()
        new_menu = sidebar.get_by_role("menu", name="New importer", exact=True)
        ai_setup_url = reverse("opencode-create-importer")
        ai_setup = new_menu.get_by_role("menuitem").first
        expect(ai_setup).to_have_text("Custom with AI")
        expect(ai_setup.locator("xpath=parent::form")).to_have_attribute("action", ai_setup_url)
        native_add = reverse("importers:new", args=[definition.plugin, definition.feed])
        expect(new_menu.locator(f'a[href="{native_add}"]')).to_be_visible()
        page.keyboard.press("Escape")
        expect(row(importer.pk)).to_have_count(0)
        expect(sidebar.locator(".library-object-row").first).to_have_attribute("data-folder-id", family_id)
        sidebar.get_by_role("button", name="Sort importers", exact=True).click()
        sort_menu = sidebar.get_by_role("menu", name="Sort importers", exact=True)
        expect(sort_menu.get_by_role("menuitemradio", name="Most snapshots")).to_have_attribute("aria-checked", "true")
        sort_menu.get_by_role("menuitemradio", name="Total size", exact=True).click()
        expect(page).to_have_url(re.compile(r"sidebar_sort=size"))
        expect(sidebar.locator(".library-object-row").first).to_have_attribute("data-folder-id", family_id)
        ai_menu = action_menu(row(CUSTOM_AI_FAMILY))
        expect(ai_menu.get_by_role("menuitem", name="Add importer").locator("xpath=parent::form")).to_have_attribute("action", ai_setup_url)
        page.keyboard.press("Escape")
        family_menu = action_menu(row(family_id))
        expect(family_menu.get_by_role("menuitem", name="Delete", exact=False)).to_have_count(0)
        page.keyboard.press("Escape")
        row(family_id).locator("button.library-branch-label").click()
        expect(row(importer.pk)).to_be_visible()
        menu = action_menu(row(importer.pk))
        for route, name in [("importers:detail", "Open importer"), ("importers:edit", "Edit importer")]:
            expect(menu.get_by_role("menuitem", name=name, exact=True)).to_have_attribute("href", reverse(route, args=[importer.pk]))
        page.keyboard.press("Escape")
        select(row(importer.pk), "importer", importer.pk, [imported_snapshot])
        check_snapshot_deletion(importer.pk, "importer", [imported_snapshot])
        action_menu(row(importer.pk)).get_by_role("menuitem", name="Delete Importer", exact=True).click()
        assert urlsplit(page.url).fragment == "delete-importer"
        importer_form = page.locator('#delete-importer form[method="post"]')
        expect(importer_form.get_by_role("button", name="Delete importer")).to_be_visible()
        expect(importer_form).to_have_attribute("action", reverse("importers:action", args=[importer.pk, "delete"]))
        page.goto(origin + view)

        choose("Scheduled Crawls", "scheduled-crawls")
        sort_by("Newest snapshot first", "newest")
        sort_by("Most snapshots", "count")
        expect(sidebar.get_by_role("link", name="New Scheduled Crawl", exact=True)).to_have_attribute(
            "href",
            reverse("admin:crawls_crawlschedule_add"),
        )
        menu = action_menu(row(schedule.pk))
        expect(menu.get_by_role("menuitem", name="Edit", exact=True)).to_have_attribute(
            "href",
            reverse("admin:crawls_crawlschedule_change", args=[schedule.pk]),
        )
        page.keyboard.press("Escape")
        toggle = row(schedule.pk).locator(".folder-toggle")
        if toggle.get_attribute("aria-expanded") == "false":
            toggle.click()
        expect(row(later_runs[-1].pk)).to_be_visible()
        expect(row(first_run.pk)).to_be_visible()
        expect(row(later_runs[0].pk)).to_have_count(0)
        more = sidebar.locator(f'.library-child-more[data-parent="{schedule.pk}"]')
        with page.expect_response(
            lambda response: "cursor" in (params := parse_qs(urlsplit(response.url).query)) and params.get("parent") == [str(schedule.pk)],
        ) as next_page:
            more.scroll_into_view_if_needed()
        assert next_page.value.ok
        expect(row(later_runs[0].pk)).to_be_visible()
        page.goto(origin + view)
        choose("Scheduled Crawls", "scheduled-crawls")
        select(row(schedule.pk), "crawl_schedule", schedule.pk, [first_run_snapshot, related_snapshot])

        toggle = row(schedule.pk).locator(".folder-toggle")
        if toggle.get_attribute("aria-expanded") == "false":
            toggle.click()
        expect(row(later_runs[-1].pk)).to_be_visible()
        select(row(later_runs[-1].pk), "crawl", later_runs[-1].pk, [related_snapshot])
        check_snapshot_deletion(later_runs[-1].pk, "crawl", [related_snapshot])
        check_snapshot_deletion(schedule.pk, "crawl_schedule", [first_run_snapshot, related_snapshot])
        menu = action_menu(row(schedule.pk))
        menu.get_by_role("menuitem", name="Delete Scheduled Crawl", exact=True).click()
        assert urlsplit(page.url).path == reverse("admin:crawls_crawlschedule_delete", args=[schedule.pk])
        expect(page.locator('form[method="post"] input[name="post"]')).to_have_count(1)
        page.goto(origin + view)
        choose("Crawls", "crawls")
        today = timezone.localdate().isoformat()
        for key in (today[:4], today[:7], today):
            expect(row(key).locator(".folder-toggle")).to_have_attribute("aria-expanded", "true")
        expect(sidebar.get_by_role("link", name="New Crawl", exact=True)).to_have_attribute("href", reverse("admin:crawls_crawl_add"))
        expect(row(imported_crawl.pk)).to_be_visible()
        row(today).locator(".folder-toggle").click()
        expect(row(imported_crawl.pk)).to_be_hidden()
        row(today).locator(".folder-toggle").click()
        expect(row(imported_crawl.pk)).to_be_visible()
        sidebar.get_by_role("button", name="Find a crawl").click()
        find_crawl = sidebar.get_by_role("searchbox", name="Find a crawl")
        find_crawl.fill("monitoring")
        expect(sidebar.locator(".library-object-row")).to_have_count(4)
        expect(row(first_run.pk).locator("a.library-link")).to_have_text("Collection monitoring")
        day = timezone.localdate(first_run.created_at).isoformat()
        find_crawl.clear()
        expect(row(imported_crawl.pk)).to_be_visible()
        expect(row(first_run.pk)).to_have_count(0)
        # Returning from delete confirmation restores expanded dates. Collapse
        # today's paginated runs so a new page can't move the older action
        # button out from under the pointer between hover and Share.
        row(today).locator(".folder-toggle").click()
        expect(row(imported_crawl.pk)).to_be_hidden()
        find_crawl.fill("monitoring")
        select(row(day), "crawl_date", day, [first_run_snapshot])
        check_snapshot_deletion(day, "crawl_date", [first_run_snapshot])
        select(row(first_run.pk), "crawl", first_run.pk, [first_run_snapshot])
        menu = action_menu(row(first_run.pk))
        for label, suffix in [("Edit", "change"), ("Delete Crawl", "delete")]:
            expect(menu.get_by_role("menuitem", name=label, exact=True)).to_have_attribute(
                "href",
                reverse(f"admin:crawls_crawl_{suffix}", args=[first_run.pk]),
            )
        page.keyboard.press("Escape")
        choose("Scheduled Crawls", "scheduled-crawls")
        assert "crawl" not in parse_qs(urlsplit(page.url).query)
        browser.close()
