"""Real completed Meta search preserves native pagination and ordering."""

from archivebox.tests.conftest import set_machine_config
from urllib.parse import urlsplit
import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["query", "meta"])
def test_completed_search_browsing(live_server, admin_user, crawl, browser_runtime, mode):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Snapshot

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    rows = Snapshot.objects.bulk_create(
        [
            Snapshot(url=f"https://www.amazon.com/item/{i}", title=f"Product {i:03}", timestamp=str(1900000000 + i), crawl=crawl)
            for i in range(65)
        ],
    )
    expected = [str(row.pk) for row in rows]
    origin = live_server.url.replace("localhost", "admin.archivebox.localhost")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        streams = []
        page.on("request", lambda request: streams.append(request.url) if "/search-stream/" in request.url else None)
        page.goto(f"{origin}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        if mode == "meta":
            page.goto(f"{origin}/admin/core/snapshot/?search_mode=meta")
        page.locator('#changelist-search [role="combobox"]').fill("amazon.com" if mode == "meta" else "meta:amazon.com")
        page.locator('#changelist-search [role="combobox"]').press("Enter")
        expect(page.locator("#result_list input.action-select")).to_have_count(50)
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        page.wait_for_load_state("networkidle")
        assert len(streams) == 1

        # The last streamed row uses the panel's one permission menu template.
        expect(page.locator("template[data-snapshot-permissions-menu]")).to_have_count(1)
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        row = page.locator("#result_list tbody tr").last
        snapshot_id = row.get_attribute("data-snapshot-id")
        permissions = row.locator(".snapshot-permissions-quick")
        current = permissions.get_attribute("data-current-permissions")
        selected = "private" if current != "private" else "unlisted"
        action_url = permissions.get_attribute("data-permissions-url")
        permissions.locator(".snapshot-permissions-button").click()
        assert current is not None
        expect(permissions.get_by_role("menuitemradio", name=current.title())).to_have_attribute("aria-checked", "true")
        with page.expect_response(
            lambda response: urlsplit(response.url).path == action_url and response.request.method == "POST",
        ) as saved:
            permissions.get_by_role("menuitemradio", name=selected.title()).click()
            permissions.locator("[data-share-save]").click()
        if "review" in saved.value.json():
            permissions.get_by_role("checkbox").check()
            permissions.get_by_role("button", name="Share anyway").click()
        assert saved.value.ok
        expect(permissions).to_have_attribute("data-current-permissions", selected)
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)

        def ids():
            return page.locator("#result_list input.action-select").evaluate_all("(els)=>els.map(e=>e.value)")

        initial = ids()
        page.locator(".paginator").get_by_role("link", name="Next", exact=True).click()
        expect(page.locator("#result_list input.action-select")).to_have_count(15)
        page.wait_for_load_state("networkidle")
        second = ids()
        assert set(initial).isdisjoint(second)
        assert set(initial + second) == set(expected)
        assert len(streams) == 1, f"Pagination restarted search: {len(streams)}"
        page.locator("th.column-title_str .text a").click()
        expect(page.locator("#result_list input.action-select")).to_have_count(50)
        page.wait_for_load_state("networkidle")
        ascending = ids()
        assert ascending == expected[:50], ascending
        page.locator("th.column-title_str .text a").click()
        page.wait_for_load_state("networkidle")
        descending = ids()
        assert descending == list(reversed(expected))[:50], descending
        assert len(streams) == 1, f"Sorting restarted search: {len(streams)}"
        page.go_back()
        page.wait_for_load_state("networkidle")
        assert ids() == ascending
        page.go_forward()
        page.wait_for_load_state("networkidle")
        assert ids() == descending
        assert len(streams) == 1, f"History restarted search: {len(streams)}"
        # A grid bookmark changes the presentation only. The same settled
        # hits, ordering and page boundaries must survive the route change.
        page.goto(f"{origin}/admin/core/snapshot/grid/?{urlsplit(page.url).query}")
        cards = page.locator(".cards input.action-select")
        expect(cards).to_have_count(50)
        assert cards.evaluate_all("(boxes) => boxes.map(box => box.value)") == descending
        page.locator(".paginator").get_by_role("link", name="Next", exact=True).click()
        expect(cards).to_have_count(15)
        assert cards.evaluate_all("(boxes) => boxes.map(box => box.value)") == list(reversed(expected))[50:]
        assert len(streams) == 1, f"Grid navigation restarted search: {len(streams)}"
        print("Completed search: 65 matches, pages50/15, title asc/desc exact, Back/Forward exact, total streams=1")
        browser.close()
    assert Snapshot.objects.get(pk=snapshot_id).permissions == selected


@pytest.mark.django_db(transaction=True)
def test_search_action_after_cache_expiration(live_server, admin_user, crawl, browser_runtime):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Folder, Snapshot
    from django.core.cache import caches

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    folder = Folder.objects.create(name="Python documentation")
    matches = [
        Snapshot.objects.create(crawl=crawl, url=url, status="sealed")
        for url in (
            "https://docs.python.org/3/library/asyncio.html",
            "https://docs.python.org/3/library/pathlib.html",
        )
    ]
    other = Snapshot.objects.create(crawl=crawl, url="https://docs.djangoproject.com/", status="sealed")
    origin = live_server.url.replace("localhost", "admin.archivebox.localhost")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 780})
        page.set_default_timeout(9000)
        page.goto(f"{origin}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        field = page.locator('#changelist-search [role="combobox"]')
        field.fill("meta:docs.python.org")
        with page.expect_event("requestfinished", predicate=lambda req: "/search-stream/" in req.url):
            field.press("Enter")
        expect(page.locator("#result_list input.action-select")).to_have_count(2)
        page.locator(".action-total-select").click()
        expect(page.locator("input.select-across")).to_have_value("1")
        caches["search_results"].clear()
        page.locator("#result_list .field-title_str").first.drag_to(page.locator(f'.folder-row[data-folder-id="{folder.pk}"]'))
        expect(page.locator(".messagelist")).to_contain_text("Moved 2 snapshot(s) to Python documentation")
        page.wait_for_load_state("networkidle")
        browser.close()
    assert set(Snapshot.objects.filter(folder=folder).values_list("pk", flat=True)) == {row.pk for row in matches}
    other.refresh_from_db()
    assert other.folder_id is None
