"""Real search must remain busy until the table finishes rendering."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
from urllib.parse import urlsplit

import pytest


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [390, 820, 1032, 1440])
def test_search_waits_for_final_table(live_server, admin_user, crawl, browser_runtime, width):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Snapshot

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    Snapshot.objects.create(
        url="https://www.rfc-editor.org/rfc/rfc8536.html",
        title="Zoneinfo format",
        timestamp="1900000000",
        crawl=crawl,
    )
    for index, module in enumerate(
        "os sys pathlib json csv sqlite3 asyncio threading subprocess socket ssl http urllib email html xml logging unittest doctest argparse configparser datetime calendar time math random statistics decimal fractions collections itertools functools operator typing enum dataclasses contextlib tempfile shutil glob".split(),
    ):
        Snapshot.objects.create(
            url=f"https://docs.python.org/3/library/{module}.html",
            title=f"Python {module}",
            timestamp=str(1900000100 + index),
            crawl=crawl,
        )

    admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(viewport={"width": width, "height": 1000})
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        cdp = page.context.new_cdp_session(page)
        cdp.send(
            "Network.emulateNetworkConditionsByRule",
            {
                "offline": False,
                "matchedNetworkConditions": [
                    {
                        "urlPattern": f"{admin_url}/admin/core/snapshot/search-stream/?*",
                        # Observe the initial state before the first progress record arrives.
                        "latency": 500,
                        "downloadThroughput": 8192,
                        "uploadThroughput": -1,
                    },
                ],
            },
        )
        editor = page.get_by_role("combobox", name="Search snapshots")
        editor.fill("zoneinfo")
        editor.press("Enter")
        status = page.locator(".archivebox-search-stream-status")
        expect(status).to_contain_text("Awaiting first byte")
        expect(status.get_by_role("progressbar")).to_have_js_property("position", -1)
        # Observe the real response during transfer, rather than racing to
        # measure the DOM after the result or requiring a separate HTTP fetch.
        progress, results = page.wait_for_function("""() => {
            const form = document.getElementById('changelist-search');
            const status = document.querySelector('.archivebox-search-stream-status');
            const table = document.getElementById('result_list');
            if (!table || !status || status.hidden || status.textContent.trim() !== 'Loading results…') return;
            if (form.getAttribute('aria-busy') !== 'true') return;
            return [status.getBoundingClientRect().toJSON(), table.getBoundingClientRect().toJSON()];
        }""").json_value()
        # The status divider must reach the results edge at every breakpoint.
        assert progress["x"] == pytest.approx(results["x"], abs=1)
        assert progress["right"] == pytest.approx(results["right"], abs=1)
        assert progress["bottom"] <= results["y"] + 1
        expect(page.locator("#result_list input.action-select")).to_have_count(1)
        expect(page.get_by_role("link", name="Zoneinfo format", exact=True)).to_be_visible()
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        expect(status).to_be_hidden()
        cdp.detach()
        assert page.locator(".snapshot-library > #content-main").evaluate("e => getComputedStyle(e).backgroundColor") == page.locator(
            ".queryset-pagination",
        ).evaluate("e => getComputedStyle(e).backgroundColor")
        for suffix in ("", "grid/"):
            page.goto(f"{admin_url}/admin/core/snapshot/{suffix}?q=zoneinfo")
            expect(page.locator("#changelist-form input.action-select")).to_have_count(1)
            expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
            # A short list leaves its pagination at the viewport bottom, rather
            # than stranding page controls directly under the only result.
            footer = page.locator(".changelist-footer").bounding_box()
            reserved = page.locator("#container").evaluate("e => parseFloat(getComputedStyle(e, '::after').height) || 0")
            assert footer is not None
            assert footer["y"] + footer["height"] == pytest.approx(1000 - reserved, abs=2)
            expect(page.locator(".queryset-pagination-summary")).to_have_text("Page 1 of 1 · 1 snapshot")
            expect(page.locator(".changelist-footer .snapshot-list-exports")).to_have_count(0)
            # The same controls remain available from the existing sidebar.
            expect(page.locator("#folder-sidebar .library-export-toggle")).to_have_count(1)
            expect(page.locator("#folder-sidebar .library-import-toggle")).to_have_count(1)

        for path, count in (("", 41), ("grid/", 41), ("?q=meta:python", 40), ("grid/?q=meta:python", 40)):
            page.goto(f"{admin_url}/admin/core/snapshot/{path}")
            expect(page.locator("#changelist-form input.action-select")).to_have_count(count)
            footer = page.locator(".changelist-footer")
            assert require(footer.bounding_box())["y"] > 1000
            # Playwright can scroll clipped ancestors programmatically. Wheel over
            # a visible result to check that a person can actually reach the footer.
            first = page.locator("#result_list tbody tr, .cards > .card").first
            first.hover()
            page.mouse.wheel(0, require(footer.bounding_box())["y"])
            expect(footer).to_be_in_viewport()
            assert (
                page.locator("#changelist-form > .results, #changelist-form > .cards").evaluate("e => e.getBoundingClientRect().bottom")
                <= require(footer.bounding_box())["y"] + 1
            )
            assert footer.evaluate("e => getComputedStyle(e).position") == "static"
        browser.close()
