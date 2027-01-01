"""The URL editor and filter panel share a CSS grid row."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.config.url_presets import default_url_exclusions
from archivebox.personas.models import Persona


@pytest.mark.django_db(transaction=True)
def test_add_filter_panel_tracks_native_textarea_resize(live_server, browser_runtime, admin_user):
    rules = "/login\n/private\n(?i)/simeronai/"
    Persona.get_or_create_default()
    Persona.objects.create(name="Reading", config={"URL_DENYLIST": rules}, created_by=admin_user)
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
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
        limits = page.locator("#crawl-limits")
        expect(page.locator("#more-options .url-filters-grid")).to_have_count(0)
        expect(page.locator("#more-summary")).not_to_contain_text("URL filters")
        sections = page.locator("#crawl-fields > details > summary")
        expect(sections).to_have_count(4)
        expect(sections).to_contain_text(["Crawl limits", "Crawl plugins", "Crawl schedule", "More options"])
        expect(limits.locator(".limit-value")).to_have_text(["1,000", "10 GB", "30 d", "2", "750 MiB", "10 min", "Keep forever"])
        expect(limits.locator(".url-filters-grid")).to_have_count(1)
        expect(limits.locator(".url-filters-toggle")).to_have_count(3)
        expect(limits.locator(".url-filters-toggle span")).to_have_text(["Only new URLs", "Same domain only", "Subpaths only"])
        expect(page.locator(".url-workbench .detected-urls-panel")).to_have_count(1)
        toggle = page.locator("#url-preview-toggle")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(panel).to_be_hidden()
        toggle.click()
        expect(panel).to_be_visible()
        exclude = panel.get_by_role("button", name="Domain", exact=True)
        exclude.click()
        expect(exclude).to_have_attribute("aria-pressed", "true")
        expect(panel.locator(".detected-url-controls")).to_contain_text("Remove exclusion")
        expect(limits.locator("#filter-summary")).to_contain_text("17 exclusions")
        expect(limits.locator("#id_url_filters_denylist")).not_to_have_value("")
        assert "URL_DENYLIST" not in page.locator("#id_config_rows .kv-key").evaluate_all("els => els.map(el => el.value)")
        exclude.click()
        expect(panel.locator(".detected-url-controls")).to_contain_text("Exclude")
        expect(limits.locator("#id_url_filters_denylist")).to_have_value(default_url_exclusions())
        persona = page.locator("#id_persona")
        original = persona.input_value()
        persona.select_option("Reading")
        expect(limits.locator("#id_url_filters_denylist")).to_have_value(rules)
        assert "URL_DENYLIST" not in page.locator("#id_config_rows .kv-key").evaluate_all("els => els.map(el => el.value)")
        # A saved Python expression must exclude the same URL here and during submission.
        editor.fill("https://github.com/simeronAI/marlin")
        expect(panel.locator(".detected-url-denied .detected-url-value")).to_have_text("https://github.com/simeronAI/marlin")
        # An existing custom exclusion can cover many URLs. Jump to the
        # matching line so the user can decide how to change its scope.
        editor.fill("https://news.ycombinator.com/private")
        # The previous URL has the same button until the next animation frame.
        expect(panel.locator(".detected-url-denied .detected-url-value")).to_have_text("https://news.ycombinator.com/private")
        panel.get_by_role("button", name="Edit exclusion", exact=True).click()
        raw = limits.locator("#id_url_filters_denylist + [data-rule-regex]")
        expect(raw).to_be_focused()
        expect(raw).to_be_in_viewport(ratio=0.95)
        assert raw.evaluate("el => el.value.slice(el.selectionStart, el.selectionEnd)") == "/private"
        expect(raw).to_have_value(rules)
        limits.locator(":scope > summary").click()
        persona.select_option(original)
        expect(limits.locator("#id_url_filters_denylist")).to_have_value(default_url_exclusions())
        editor.clear()
        expect(panel).to_be_hidden()
        expect(toggle).to_be_disabled()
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
        assert before is not None
        page.mouse.move(before["x"] + before["width"] - 3, before["y"] + before["height"] - 3)
        page.mouse.down()
        page.mouse.move(before["x"] + before["width"] - 3, before["y"] + before["height"] + 100, steps=5)
        page.mouse.up()
        after = editor.bounding_box()
        box = panel.bounding_box()
        assert after is not None
        assert after["height"] > before["height"] + 50
        assert box is not None
        assert box["x"] > after["x"] + after["width"]
        assert abs(box["y"] - after["y"]) <= 1
        assert abs(box["height"] - after["height"]) <= 1
        assert not panel.evaluate("element => element.style.height")
        page.set_viewport_size({"width": 390, "height": 844})
        assert require(panel.bounding_box())["y"] > require(editor.bounding_box())["y"]
        assert require(panel.bounding_box())["height"] >= 240
        add = None
        for width in (390, 556, 768, 1024, 1600):
            page.set_viewport_size({"width": width, "height": 900})
            header = page.locator("#header").bounding_box()
            toolbar = page.locator("#user-tools").bounding_box()
            assert header is not None
            assert toolbar is not None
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
        assert add is not None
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
        expect(page.locator("#filter-summary")).to_have_text("2 hops · 16 exclusions")
        expect(page.locator("#limit-summary")).to_contain_text("17 URLs")
        schedule = page.locator("#schedule")
        expect(schedule.get_by_label("Repeat interval")).to_be_visible()
        expect(page.locator("#id_schedule")).to_be_hidden()
        schedule.get_by_label("Repeat interval").select_option(label="Weekly")
        expect(schedule.get_by_label("Day of week")).to_have_value("0")
        expect(schedule.get_by_label("Time of day")).to_have_value("00:00")
        schedule.get_by_role("button", name="Advanced").click()
        expect(page.locator("#id_schedule")).to_be_visible()
        expect(schedule.get_by_role("link", name="Cron Format Helper")).to_have_attribute("href", "https://crontab.guru/")
        schedule.get_by_role("button", name="Advanced").click()
        expect(page.locator("#schedule-summary")).to_have_text("weekly")
        expect(page.locator("#id_start_paused")).to_be_hidden()
        page.locator("#more-options > summary").click()
        page.get_by_role("checkbox", name="Start Paused", exact=True).check()
        page.locator("#more-options > summary").click()
        expect(page.locator("#more-summary")).to_contain_text("Start Paused")
        expect(page.locator("#schedule-summary")).to_have_text("weekly")
        expect(page.locator("#submit")).to_have_text("Create Crawl (paused)")
        for width in (320, 390, 768, 1280):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            expect(page.locator("#schedule-summary")).to_be_hidden()
            expect(page.locator("#submit")).to_be_in_viewport()
        page.locator("summary:has(#schedule-summary)").click()
        expect(page.locator("#schedule-summary")).to_be_visible()
        expect(page.locator("#schedule-summary")).to_have_text("weekly")
        browser.close()
