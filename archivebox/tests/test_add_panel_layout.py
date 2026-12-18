"""The URL editor and filter panel share a CSS grid row."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.machine.models import Machine


@pytest.mark.django_db(transaction=True)
def test_add_filter_panel_tracks_native_textarea_resize(live_server, browser_runtime, admin_user):
    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    origin = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 1200})
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(f"{origin}/add/")
        expect(page.get_by_role("heading", name="Add URLs to Your Archive", exact=True)).to_be_visible()
        editor = page.locator('textarea[name="url"]')
        panel = page.locator(".detected-urls-panel")
        expect(panel).to_be_hidden()
        expect(page.locator("#submit")).to_be_in_viewport()
        expect(page.locator("#plugin-settings")).to_be_hidden()
        expect(page.locator(".crawl-limit-grid")).to_be_hidden()
        expect(page.locator(".url-filters-grid")).to_be_hidden()
        expect(page.locator(".crawl-help pre")).to_be_hidden()
        page.locator(".crawl-help > summary").click()
        expect(page.locator(".crawl-help pre")).to_be_visible()
        expect(page.locator(".crawl-help")).to_contain_text("https://news.ycombinator.com")
        page.locator(".crawl-help > summary").click()
        editor.fill("https://news.ycombinator.com/")
        toggle = page.get_by_role("button", name="Filter URLs", exact=True)
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(panel).to_be_hidden()
        toggle.click()
        expect(panel).to_be_visible()
        editor.clear()
        expect(panel).to_be_hidden()
        expect(toggle).to_be_hidden()
        editor.fill("https://example.com/\nhttps://example.org/")
        expect(panel).to_be_visible()
        typography = page.evaluate("""() => {
            const properties = ['font', 'padding', 'tabSize', 'letterSpacing', 'wordSpacing', 'textIndent', 'textTransform'];
            return ['textarea[name="url"]', '#url-highlight-layer'].map(selector => {
                const style = getComputedStyle(document.querySelector(selector));
                return properties.map(name => style[name]);
            });
        }""")
        assert typography[0] == typography[1]

        before = editor.bounding_box()
        page.mouse.move(before["x"] + before["width"] - 3, before["y"] + before["height"] - 3)
        page.mouse.down()
        page.mouse.move(before["x"] + before["width"] - 3, before["y"] + before["height"] + 100, steps=5)
        page.mouse.up()
        after = editor.bounding_box()
        box = panel.bounding_box()
        assert after["height"] > before["height"] + 50
        assert abs(box["y"] - after["y"]) <= 1
        assert abs(box["height"] - after["height"]) <= 1
        assert not panel.evaluate("element => element.style.height")
        page.set_viewport_size({"width": 390, "height": 844})
        assert panel.bounding_box()["y"] > editor.bounding_box()["y"]
        assert panel.bounding_box()["height"] >= 240
        for width in (390, 556, 768, 1024, 1600):
            page.set_viewport_size({"width": width, "height": 900})
            header = page.locator("#header").bounding_box()
            toolbar = page.locator("#user-tools").bounding_box()
            assert toolbar["y"] >= header["y"]
            assert toolbar["y"] + toolbar["height"] <= header["y"] + header["height"], f"Toolbar outside header at {width}px"
            assert toolbar["x"] + toolbar["width"] <= width
            if width >= 768:
                add = page.locator(".navbar-add-link")
                add.hover()
                edge = add.evaluate("el => getComputedStyle(el).borderTop")
                assert edge == add.evaluate("el => getComputedStyle(el).borderBottom")
                page.mouse.down()
                try:
                    expect(add).not_to_have_css("transform", "none")
                finally:
                    # Release outside Add so the editor keeps its contents.
                    page.mouse.move(10, 200)
                    page.mouse.up()
                expect(add).to_have_css("transform", "none")
        page.emulate_media(reduced_motion="reduce")
        add.hover()
        page.mouse.down()
        try:
            expect(add).to_have_css("transform", "none")
            expect(add).not_to_have_css("box-shadow", "none")
        finally:
            page.mouse.move(10, 200)
            page.mouse.up()
        editor.fill("\n".join(f"https://example.com/{i}" for i in range(101)))
        expect(page.locator("#detected-urls-summary")).to_have_text(">100 total")
        assert page.locator(".detected-url-item").count() == 100
        page.goto(f"{origin}/add/?url=https://news.ycombinator.com/&depth=2&max_urls=17#schedule")
        expect(page.locator("#filter-summary")).to_have_text("2 hops")
        expect(page.locator("#limit-summary")).to_contain_text("17 URLs")
        expect(page.locator("#id_schedule")).to_be_visible()
        page.get_by_role("button", name="Set schedule to weekly").click()
        page.locator("#id_start_paused").check()
        page.locator(".advanced-section > summary").click()
        expect(page.locator("#advanced-summary")).to_have_text("weekly · Start paused")
        expect(page.locator("#submit")).to_have_text("Create Crawl (paused)")
        for width in (320, 390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            expect(page.locator("#submit")).to_be_in_viewport()
        browser.close()
