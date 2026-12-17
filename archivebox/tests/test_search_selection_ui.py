"""Real streamed search refreshes preserve the user's bulk selection."""

import json
import re
import shutil
from uuid import UUID

import pytest


@pytest.mark.django_db(transaction=True)
def test_search_waves_preserve_selection(archivebox_daemon_server, browser_runtime, subtests):
    from playwright.sync_api import sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.tests.test_orm_helpers import use_archivebox_db
    from archivebox.tests.test_snapshot_output_stacks import IMAGE_FIXTURE
    from django.contrib.auth import get_user_model

    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", BASE_URL="http://archivebox.localhost", WEB_CONCURRENCY="1")
    server.wait_for_workers(("worker_uvicorn",))
    with use_archivebox_db(server.data_dir):
        owner = get_user_model().objects.create_superuser(username="selection-admin", password="testpassword")
        crawl = Crawl.objects.create(urls="https://streamselection.example", created_by=owner, status="sealed", retry_at=None)
        for index in range(62):
            late = index >= 60
            snap = Snapshot.objects.create(
                id=UUID(int=index + 1),
                url=f"https://streamselection.example/{index}",
                title=f"Archived file {index}" if late else f"Streamselection {index}",
                crawl=crawl,
                status="sealed",
                retry_at=None,
            )
            if late:
                from archivebox.tests.test_search import index_text

                index_text(snap, "details " * 650_000 + " late-match", server.data_dir)
            else:
                path = snap.output_dir / "screenshot" / "screenshot.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(IMAGE_FIXTURE, path)
                ArchiveResult.objects.create(
                    snapshot=snap,
                    plugin="screenshot",
                    status="succeeded",
                    output_str="screenshot.png",
                    output_files={"screenshot.png": {"size": path.stat().st_size, "mimetype": "image/png"}},
                )

    admin_url = f"http://admin.archivebox.localhost:{server.port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        try:
            # The four selection modes share read-only captured content and
            # the same search index, but must not share browser-session state.
            for width in (390, 1600):
                for across in (False, True):
                    with subtests.test(width=width, across=across):
                        context = browser.new_context(viewport={"width": width, "height": 1000})
                        try:
                            _check_search_waves(context.new_page(), admin_url, owner.username, across, width)
                        finally:
                            context.close()
        finally:
            browser.close()


def _check_search_waves(page, admin_url, username, across, width):
    from playwright.sync_api import expect

    page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
    page.locator('[name="username"]').fill(username)
    page.locator('[name="password"]').fill("testpassword")
    page.get_by_role("button", name="Log in", exact=True).click()
    page.locator('#changelist-search [role="combobox"]').fill('title:Streamselection OR "late-match"')
    # Rows can now arrive several times before the deep scan has finished.
    # Exercise selection during that interval, then check the settled UI
    # against the actual stream completion event.
    with page.expect_event("requestfinished", predicate=lambda request: "/search-stream/" in request.url) as search:
        page.locator('#changelist-search [role="combobox"]').press("Enter")
        checkboxes = page.locator("#result_list input.action-select")
        expect(checkboxes).to_have_count(50)
        old_row = page.locator("#result_list tbody tr").first.element_handle()
        preview = page.locator("#result_list tbody tr").first.locator(".snapshot-thumbnail img.screenshot-thumbnail")
        expect(preview).to_be_visible()
        image = preview.element_handle()
        source = image.get_attribute("src")
        selected_id = checkboxes.first.input_value()
        if across:
            if width <= 767:
                page.locator(".snapshot-count-toggle").click()
                page.locator('#snapshot-count-menu [data-selection="matches"]').click()
            else:
                page.locator(".action-total-select").click()
            expect(page.locator("input.select-across")).to_have_value("1")
        else:
            checkboxes.first.check()
    expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
    page.wait_for_load_state("networkidle")
    expect(page.locator(".action-summary")).to_have_attribute("data-display-count", "62")
    expect(page.locator("[data-pagination-count]")).to_have_text("62")
    # Once the rank page has a lookahead, only its final pagination and
    # total need another fragment. The two late hits still count and sort.
    search_response = search.value.response()
    assert search_response is not None and search_response.ok
    fragments = [json.loads(line.split(" ", 1)[1]) for line in search_response.text().splitlines() if line.startswith(("first ", "rows "))]
    filled = [i for i, fragment in enumerate(fragments) if "X-ArchiveBox-Search-Page-Filled" in fragment["headers"]]
    assert filled and len(fragments) - filled[0] <= 2
    assert fragments[-1]["done"] and fragments[-1]["count"] == 62
    assert old_row.evaluate("row => row.isConnected")
    assert image.evaluate(
        "(el, original) => el.isConnected && el.getAttribute('src') === original && el.complete && el.naturalWidth > 0",
        source,
    )
    expect(page.locator(f'input.action-select[value="{selected_id}"]')).to_be_checked()
    expect(page.locator("input.action-select:checked")).to_have_count(50 if across else 1)
    expect(page.locator("input.select-across")).to_have_value("1" if across else "0")
    expect(page.locator("#result_list tbody tr").first).to_have_js_property("draggable", width > 767)
    if width <= 767:
        summary = page.locator(".action-summary")
        count = page.locator(".snapshot-count-toggle")
        total = summary.get_attribute("data-display-count")
        expect(count).to_have_text(total if across else f"1/{total}")
        if across:
            expect(count).to_have_class(re.compile(r"all-selected"))
        count.click()
        expect(page.locator("#snapshot-count-menu [data-select-matches]")).to_have_text(f"Select all {total} matches")
        page.keyboard.press("Escape")
        # Native column sorting remains available at the desktop breakpoint.
        page.set_viewport_size({"width": 1600, "height": 1000})
    sort_requests = []
    page.on("request", lambda request: sort_requests.append(request.url) if "/search-stream/" in request.url else None)
    page.locator("#result_list th.column-title_str .text a").click()
    # These late matches were outside the first page until sorting.
    expect(page.locator("#result_list td.field-title_str .status-fetched").first).to_have_text("Archived file 60")
    assert not sort_requests
    if across and width > 767:
        # A fresh sorted stream must also admit a late index hit ahead of
        # a full page of metadata matches under the requested column order.
        from urllib.parse import urlencode

        params = urlencode({"q": '"late-match" OR title:Streamselection', "search_mode": "query", "o": "4"})
        with page.expect_event("requestfinished", predicate=lambda request: "/search-stream/" in request.url):
            page.goto(f"{admin_url}/admin/core/snapshot/?{params}")
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        expect(page.locator("#result_list td.field-title_str .status-fetched").first).to_have_text("Archived file 60")
        expect(page.locator(".action-summary")).to_have_attribute("data-display-count", "62")
