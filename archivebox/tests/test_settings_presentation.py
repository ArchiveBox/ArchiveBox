"""Published documentation conventions and native settings disclosure behavior."""

import json
import re

from playwright.sync_api import expect, sync_playwright

from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.plugins.documentation import get_plugin_documentation

from .conftest import cli_env, create_admin_and_token, get_free_port, run_archivebox_cmd, start_archivebox_server, stop_archivebox_process


def test_documentation_matches_installed_gallery_metadata():
    catalog = get_plugin_catalog()
    assert {"puppeteer", "screenshot", "mobilesize", "ssl", "vidgrid", "documents", "zip"} <= set(catalog)
    for name, plugin in catalog.items():
        links = get_plugin_documentation(name)
        assert links["docs_url"] == f"https://plugins.archivebox.io/#{name}"
        config = plugin.path / "config.json"
        if config.is_file():
            schema = json.loads(config.read_text())
        else:
            assert (plugin.path / "templates" / "snapshot_list" / name / "index.html").is_file() or any(
                (plugin.path / "templates/cards").glob("*/card.html"),
            )
            assert plugin.manifest == {}
            schema = {}
        recipe = json.loads((plugin.path / schema["screenshot"]).read_text()) if schema.get("screenshot") else {}
        cards = list((plugin.path / "templates/cards").glob("*/card.html"))
        expected = bool(recipe or any(card.with_name("full.html").is_file() for card in cards) or (cards and not schema.get("card_hidden")))
        assert bool(links["screenshot_url"]) is expected, name
        if expected:
            slug = re.sub(r"[^a-z0-9]+", "-", recipe.get("view", f"Snapshot View ({name})").lower()).strip("-")
            assert links["screenshot_url"] == f"https://archivebox.io/screenshots/{slug}-desktop.png"
            assert links["screenshot_page_url"] == f"https://archivebox.io/screenshots/#{slug}"
    assert get_plugin_documentation("mobilesize")["screenshot_url"].endswith("/snapshot-view-mobilesize-desktop.png")
    assert get_plugin_documentation("screenshot")["screenshot_url"].endswith("/snapshot-view-screenshot-desktop.png")
    assert get_plugin_documentation("ssl")["screenshot_url"] == ""
    assert get_plugin_documentation("vidgrid")["screenshot_url"] == ""
    assert get_plugin_documentation("documents")["screenshot_url"].endswith("/snapshot-view-documents-desktop.png")
    assert get_plugin_documentation("zip")["screenshot_url"].endswith("/snapshot-view-zip-desktop.png")


def test_settings_advanced_search_and_native_validation(initialized_archive, browser_runtime):
    root = initialized_archive
    create_admin_and_token(root)
    port = get_free_port()
    # This test exercises settings, not request distribution between Uvicorn workers.
    env = cli_env(port=port, server=True, WEB_CONCURRENCY="1")
    server = start_archivebox_server(root, env=env, port=port, log_name="presentation-server.log")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            base = f"http://admin.archivebox.localhost:{port}"
            page.goto(base + "/admin/login/")
            page.get_by_label("Username:", exact=True).fill("apitestadmin")
            page.get_by_label("Password:", exact=True).fill("testpass123")
            page.get_by_role("button", name="Log in", exact=True).click()
            page.goto(base + "/admin/machine/machine/")
            page.locator("#result_list tbody .field-id_display").filter(has_text="CURRENT").get_by_role("link").click()
            search = page.get_by_role("searchbox", name="Search plugin settings")
            page.locator('[role="tab"][data-plugin="wget"]').click()
            wget = page.locator('.plugin-card[data-plugin-name="wget"]')
            expect(wget.get_by_role("link", name="Docs ↗", exact=True)).to_have_attribute("href", "https://plugins.archivebox.io/#wget")
            expect(wget.locator(".plugin-config-field").filter(has=page.locator('[data-config-key="WGET_TIMEOUT"][name]'))).to_be_visible()
            binary = wget.locator('[data-config-key="WGET_BINARY"][name]')
            expect(binary).not_to_be_visible()
            search.fill("WGET_BINARY")
            expect(binary).to_be_visible()
            expect(wget.locator(".plugin-advanced")).to_have_js_property("open", True)

            # A plugin without gallery screenshots must not render a broken image slot.
            assert page.locator('.plugin-card[data-plugin-name="ssl"] .config-plugin-preview').count() == 0
            screenshot = page.locator('.plugin-card[data-plugin-name="screenshot"]')
            expect(screenshot.locator("[data-plugin-preview-src]")).to_have_attribute(
                "data-plugin-preview-src",
                "https://archivebox.io/screenshots/snapshot-view-screenshot-desktop.png",
            )

            search.fill("SEARCH_BACKEND_SONIC_PORT")
            sonic = page.locator('.plugin-card[data-plugin-name="search_backend_sonic"]')
            advanced = sonic.locator(".plugin-advanced")
            sonic_port = sonic.locator('[data-config-key="SEARCH_BACKEND_SONIC_PORT"][name]')
            expect(advanced).to_have_js_property("open", True)
            expect(sonic_port).to_be_visible()
            sonic_port.fill("65536")
            assert sonic_port.evaluate("input => input.validity.rangeOverflow")
            search.fill("")
            advanced.locator(":scope > summary").click()
            expect(advanced).to_have_js_property("open", False)
            page.locator('[role="tab"][data-plugin="screenshot"]').click()
            posted = []
            page.on("request", lambda request: posted.append(request.url) if request.method == "POST" else None)
            page.locator('button[name="_continue"]').click()
            expect(page.locator('[role="tab"][data-plugin="search_backend_sonic"]')).to_have_attribute("aria-selected", "true")
            expect(advanced).to_have_js_property("open", True)
            expect(sonic_port).to_be_focused()
            assert posted == [], "Invalid advanced fields must be revealed before submitting"
            sonic_port.fill("1492")
            page.locator('button[name="_continue"]').click()
            expect(page.locator(".success")).to_be_visible()
            browser.close()
        saved = run_archivebox_cmd(
            [
                "manage",
                "shell",
                "-c",
                "from archivebox.machine.models import Machine; print(Machine.current().config['SEARCH_BACKEND_SONIC_PORT'])",
            ],
            cwd=root,
            timeout=60,
        )
        assert saved.returncode == 0, saved.stdout + saved.stderr
        assert saved.stdout.strip().splitlines()[-1] == "1492"
    finally:
        stop_archivebox_process(server)
