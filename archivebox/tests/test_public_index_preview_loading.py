"""Public snapshot rows request replay media only as it enters the viewport."""

from playwright.sync_api import ViewportSize
import shutil
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest


@pytest.mark.django_db(transaction=True)
def test_public_index_loads_media_on_scroll_and_streamed_search(crawl, live_server, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    base_url = f"http://archivebox.localhost:{port}"
    origin = f"http://web.archivebox.localhost:{port}"
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": base_url, "PUBLIC_INDEX": True}
    machine.save(update_fields=["config"])
    assets = Path(__file__).parents[2] / "publicsite/assets"
    for index in range(51):
        saved = Snapshot.objects.create(
            url=f"https://archivebox.io/screenshots/?preview={index}",
            title=f"ArchiveBox screenshot indexpreview{index:02}",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            config={"PERMISSIONS": "public"},
        )
        for plugin, filename, source, mimetype in (
            ("screenshot", "screenshot.png", assets / "social-card.png", "image/png"),
            ("favicon", "favicon.ico", assets / "favicon.ico", "image/x-icon"),
        ):
            file = saved.output_dir / plugin / filename
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, file)
            size = file.stat().st_size
            ArchiveResult.objects.create(
                snapshot=saved,
                plugin=plugin,
                status=ArchiveResult.StatusChoices.SUCCEEDED,
                output_str=filename,
                output_files={filename: {"size": size, "mimetype": mimetype}},
                output_size=size,
            )

    def expect_media(row):
        card = row.locator(".snapshot-thumbnail iframe")
        expect(card).to_be_visible()
        assert urlsplit(card.get_attribute("src")).hostname.startswith("snap-")
        expect(card).to_have_attribute("sandbox", "allow-scripts allow-same-origin")
        screenshot = row.frame_locator(".snapshot-thumbnail iframe").locator("img").first
        expect(screenshot).to_be_visible()
        expect(screenshot).to_have_js_property("complete", True)
        assert screenshot.evaluate("image => image.naturalWidth") > 0
        favicon = row.locator(".snapshot-url img.link-favicon")
        expect(favicon).to_have_js_property("complete", True)
        assert favicon.evaluate("image => image.naturalWidth") > 0

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        viewport: ViewportSize = {"width": 1366, "height": 768}
        page = browser.new_page(viewport=viewport)
        page.goto(f"{origin}/public/", wait_until="load")
        rows = page.locator("tr.snapshot-row")
        expect(rows).to_have_count(50)
        next_page = page.get_by_role("navigation", name="Snapshot pages").get_by_role("link", name="next", exact=True).get_attribute("href")
        below_fold = rows.last
        assert below_fold.evaluate("row => row.getBoundingClientRect().top > innerHeight")
        expect(below_fold.locator("iframe, img.link-favicon")).to_have_count(0)
        expect_media(rows.first)
        below_fold.get_by_role("img", name="Preview of archivebox.io").scroll_into_view_if_needed()
        expect_media(below_fold)

        # Stream a previously unseen result into the list without a page navigation.
        search = page.get_by_role("combobox", name="Search snapshots")
        with page.expect_response(lambda response: "/public/search-stream/" in response.url):
            search.fill("meta:indexpreview25")
            search.press("Enter")
        expect(rows).to_have_count(1)
        expect(rows.first.get_by_role("link", name="ArchiveBox screenshot indexpreview25", exact=True)).to_be_visible()
        expect_media(rows.first)

        page.close()

        no_script = browser.new_context(java_script_enabled=False, viewport=viewport)
        fallback = no_script.new_page()
        fallback.goto(urljoin(f"{origin}/public/", next_page), wait_until="load")
        expect(fallback.locator("tr.snapshot-row")).to_have_count(1)
        row = fallback.locator("tr.snapshot-row").first
        expect_media(row)
        with fallback.expect_navigation() as opened:
            row.get_by_role("link", name="Open archived snapshot:", exact=False).click()
        assert opened.value.status == 200
        no_script.close()
        browser.close()
