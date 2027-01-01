"""Exercise URL rule generation and preview through the authenticated server."""

from archivebox.tests import require
import json
import os
import re
import sqlite3
from pathlib import Path

import requests
from playwright.sync_api import expect, sync_playwright

from .conftest import (
    cli_env,
    create_admin_and_token,
    get_free_port,
    run_archivebox_cmd,
    run_python_cwd,
    start_archivebox_server,
    stop_archivebox_process,
)
from .test_ui_add_view_runtime import _login_to_add_view


def test_url_rule_composer_uses_crawl_filter_semantics(initialized_archive):
    root = initialized_archive
    create_admin_and_token(root)
    port = get_free_port()
    server = start_archivebox_server(root, env=cli_env(port=port, server=True), port=port, log_name="rules-server.log")
    try:
        session, _page, csrf = _login_to_add_view(port)
        host = f"admin.archivebox.localhost:{port}"
        endpoint = f"http://127.0.0.1:{port}/admin/machine/url-rules/preview/"
        headers = {"Host": host, "Referer": f"http://{host}/add/", "X-CSRFToken": csrf}

        def post(**payload):
            response = session.post(endpoint, headers=headers, json=payload, timeout=10)
            assert response.status_code == 200, response.text
            return response.json()

        for mode, accepted, rejected in (
            (
                "domain",
                ["https://example.com/", "HTTP://EXAMPLE.COM:8080/a"],
                ["https://sub.example.com/", "https://example.com.evil/", "https://evil/?example.com"],
            ),
            ("subdomains", ["https://example.com/", "https://a.b.example.com/x"], ["https://notexample.com/", "https://example.com.evil/"]),
            (
                "path",
                ["https://example.com/Docs", "https://example.com/Docs?x=1"],
                ["https://example.com/docs", "https://example.com/Docs/a", "https://example.com/DocsExtra"],
            ),
            (
                "descendants",
                ["https://example.com/Docs", "https://example.com/Docs/a"],
                ["https://example.com/docs", "https://example.com/DocsExtra"],
            ),
        ):
            generated = post(entries="https://example.com/Docs", mode=mode)["generated"]
            result = post(allowlist=generated, denylist="", urls="\n".join(accepted + rejected))
            assert result["errors"] == []
            assert [row["allowed"] for row in result["results"]] == [True] * len(accepted) + [False] * len(rejected), result

        # Existing bare-domain rules include subdomains; deny wins, and raw regex is case sensitive.
        result = post(
            allowlist="example.com",
            denylist="/Blocked",
            urls="https://a.example.com/ok\nhttps://example.com/Blocked\nhttps://example.com/blocked\nhttps://elsewhere.test/",
        )
        assert [row["allowed"] for row in result["results"]] == [True, False, True, False]
        assert result["results"][1]["reason"] == "denylist"
        assert result["results"][1]["deny_matches"] == ["/Blocked"]
        result = post(
            denylist="/extra$",
            urls="https://x.com/intent/like?tweet_id=123\nhttps://archivebox.io/extra\nhttps://archivebox.io/",
        )
        assert [row["allowed"] for row in result["results"]] == [False, False, True]
        result = post(
            default_denylist="cdn.archivebox.io",
            denylist="/extra$",
            urls="https://cdn.archivebox.io/\nhttps://archivebox.io/extra",
        )
        assert [row["allowed"] for row in result["results"]] == [False, False]
        assert post(allowlist="", denylist="", urls="https://elsewhere.test/")["results"][0]["allowed"] is True
        assert post(allowlist="[", denylist="", urls="https://example.com/")["errors"][0]["field"] == "allowlist"
        assert post(allowlist="*.example.com", denylist="", urls="https://a.example.com/")["errors"] == []
        assert post(entries="example.com\nexample.com\nexample.org", mode="domain")["generated"].count("\n") == 1
        root_rule = post(entries="https://example.com/", mode="path")["generated"]
        assert [
            row["allowed"]
            for row in post(allowlist=root_rule, urls="https://example.com\nhttps://example.com/?x=1\nhttps://example.com/a")["results"]
        ] == [True, True, False]
        port_rule = post(entries="https://example.com:8443/a+b", mode="path")["generated"]
        assert [
            row["allowed"]
            for row in post(allowlist=port_rule, urls="https://example.com:8443/a+b\nhttps://example.com/a+b\nhttps://example.com:8443/ab")[
                "results"
            ]
        ] == [True, False, False]
        invalid = session.post(endpoint, headers=headers, json={"entries": "javascript:alert(1)", "mode": "domain"}, timeout=10)
        assert invalid.status_code == 400
        assert session.get(endpoint, headers={"Host": host}, timeout=10).status_code == 405
        assert session.post(endpoint, headers={"Host": host}, json={"urls": "https://example.com/"}, timeout=10).status_code == 403

        anonymous = requests.Session()
        login = anonymous.get(f"http://127.0.0.1:{port}/admin/login/", headers={"Host": host}, timeout=10)
        anonymous_csrf = require(re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', login.text)).group(1)
        forbidden = anonymous.post(
            endpoint,
            headers={**headers, "X-CSRFToken": anonymous_csrf},
            json={"urls": "https://example.com/"},
            timeout=10,
        )
        assert forbidden.status_code == 403
        created = run_archivebox_cmd(
            [
                "manage",
                "shell",
                "-c",
                "from django.contrib.auth.models import User, Permission; "
                "user = User.objects.create_user(username='rules-staff', password='rules-password', is_staff=True); "
                "user.user_permissions.add(Permission.objects.get(content_type__app_label='crawls', codename='add_crawl'))",
            ],
            cwd=root,
            timeout=60,
        )
        assert created.returncode == 0, created.stdout + created.stderr
        logged_in = anonymous.post(
            f"http://127.0.0.1:{port}/admin/login/",
            headers={"Host": host, "Referer": f"http://{host}/admin/login/"},
            data={"csrfmiddlewaretoken": anonymous_csrf, "username": "rules-staff", "password": "rules-password", "next": "/admin/"},
            allow_redirects=False,
            timeout=10,
        )
        assert logged_in.status_code == 302
        staff_page = anonymous.get(f"http://127.0.0.1:{port}/add/", headers={"Host": host}, timeout=10)
        assert staff_page.status_code == 200
        staff_csrf = require(re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', staff_page.text)).group(1)
        forbidden = anonymous.post(
            endpoint,
            headers={**headers, "X-CSRFToken": staff_csrf},
            json={"urls": "https://example.com/"},
            timeout=10,
        )
        assert forbidden.status_code == 403
    finally:
        stop_archivebox_process(server)


def test_add_rule_composer_and_concurrency_save_existing_values(initialized_archive, browser_runtime, tmp_path):
    root = initialized_archive
    create_admin_and_token(root)
    port = get_free_port()
    server = start_archivebox_server(root, env=cli_env(port=port, server=True), port=port, log_name="rules-browser.log")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            folder_requests = []

            def record_folder_lookup(request):
                if "/folders/autocomplete/" in request.url:
                    folder_requests.append(request.url)

            page.on("request", record_folder_lookup)
            base = f"http://admin.archivebox.localhost:{port}"
            page.goto(base + "/admin/login/")
            page.get_by_label("Username:", exact=True).fill("apitestadmin")
            page.get_by_label("Password:", exact=True).fill("testpass123")
            page.get_by_role("button", name="Log in", exact=True).click()
            page.goto(base + "/add/")
            reply = "https://news.ycombinator.com/reply?id=43113050"
            page.locator('[name="url"]').fill(f"{reply}\nhttps://news.ycombinator.com/item?id=43113050")
            expect(page.locator(".detected-url-denied .detected-url-value")).to_have_text(reply)
            expect(page.locator(".detected-url-denied button")).to_have_count(0)
            page.locator('[name="url"]').fill("https://example.com/docs/article")
            save = page.get_by_role("button", name="Quick Save", exact=True)
            import_urls = page.get_by_role("button", name="Bulk Import", exact=True)
            expect(save).to_have_attribute("aria-pressed", "true")
            expect(page.locator("#submit")).to_have_text("Save pages")
            browser_import = page.get_by_role("link", name="Import from browser", exact=True)
            expect(browser_import).to_be_visible()
            logo = browser_import.locator("img")
            expect(logo).to_have_attribute("src", re.compile(r"personas/chrome.*.svg"))
            assert logo.evaluate("el => el.complete && el.naturalWidth > 0")
            expect(browser_import).to_have_attribute("href", "/admin/personas/persona/add/?import_mode=discovered")
            expect(page.locator(".persona-field a").filter(has_text="Cookies & plugins")).to_have_count(0)
            expect(page.get_by_role("radiogroup", name="Archive linked pages")).to_be_visible()
            expect(page.get_by_role("radio", name="Just these URLs")).to_be_checked()
            one_hop = page.get_by_role("radio", name="+1 hop out", exact=True)
            expect(one_hop).to_be_visible()
            expect(page.get_by_role("radio", name="+2", exact=True)).to_be_visible()
            more_depths = page.get_by_role("button", name="More depths")
            expect(more_depths).to_have_attribute("aria-expanded", "false")
            expect(page.get_by_text("1 hop is usually enough", exact=False)).to_have_count(0)
            whole_domain = page.get_by_role("button", name="+ Whole domain", exact=True)
            expect(whole_domain).to_be_visible()
            import_urls.click()
            expect(page.locator("#submit")).to_be_hidden()
            imports = page.locator("#import-options")
            assert imports.evaluate("panel => panel.offsetWidth === document.querySelector('.add-tasks').offsetWidth")
            assert imports.evaluate("panel => panel.scrollWidth <= panel.clientWidth")
            custom = imports.get_by_role("link", name="Custom Importer", exact=True)
            expect(imports.locator("hr + a").filter(has_text="Custom Importer")).to_be_visible()
            expect(custom.locator("xpath=following-sibling::a[1]")).to_have_text("RSS Feed")
            with page.expect_popup() as popup:
                custom.click()
            setup = popup.value
            expect(setup).to_have_url(base + "/admin/importers/#custom-importer")
            expect(setup.locator('#custom-importer form[action="/admin/importers/custom/"] button')).to_be_in_viewport()
            setup.close()
            for label, href in {
                "Social Media": "/admin/importers/",
                "Via browser extension": "https://extension.archivebox.io/",
                "ArchiveBox for iOS": "https://app.archivebox.io/",
                "ArchiveBox for Android": "https://android.archivebox.io/",
                "REST API": "/api/v1/docs#/ArchiveBox%20CLI%20Sub-Commands/archivebox_api_v1_cli_cli_add",
                "CLI": "https://github.com/ArchiveBox/ArchiveBox/wiki/Usage#import-a-list-of-urls-from-a-text-file",
            }.items():
                link = imports.get_by_role("link", name=label, exact=True)
                expect(link).to_be_visible()
                expect(link).to_have_attribute("href", href)
                expect(link).to_have_attribute("target", "_blank")
            source = tmp_path / "links.txt"
            source.write_text("https://www.w3.org/DesignIssues/Architecture.html")
            with page.expect_file_chooser() as picker:
                imports.get_by_role("button", name="Upload file (or drag)").click()
            picker.value.set_files(source)
            expect(save).to_have_attribute("aria-pressed", "true")
            expect(page.locator('[name="url"]')).to_have_value("https://example.com/docs/article\n" + source.read_text())
            page.locator('[name="url"]').fill("https://example.com/docs/article")
            import_urls.click()
            follow = page.get_by_role("button", name=re.compile("Follow links"))
            follow.click()
            expect(page.locator('[name="url"]')).to_have_value("https://example.com/docs/article")
            expect(page.locator("#filter-summary")).to_have_text("1 hop · 16 exclusions")
            expect(page.locator("#submit")).to_have_text("Create Crawl and Start Archiving")
            expect(page.locator('[name="depth"][value="4"]')).to_be_hidden()
            expect(page.locator("#crawl-limits .url-filters-grid")).to_be_visible()
            expect(page.locator(".url-filters-grid > details[open]")).to_have_count(0)
            import_urls.click()
            save.click()
            expect(one_hop).to_be_checked()
            limits = page.locator("#crawl-limits")
            just_urls = page.get_by_role("radio", name="Just these URLs")
            just_urls.check()
            expect(page.locator('[name="depth"][value="0"]')).to_be_checked()
            expect(limits).to_have_js_property("open", False)
            limits.locator(":scope > summary").click()
            expect(limits.locator(".url-filters-grid")).to_be_visible()
            expect(page.locator("#filter-summary")).to_have_text("Just these URLs · 16 exclusions")
            just_urls.click()
            expect(limits).to_have_js_property("open", False)
            expect(limits.locator(".crawl-limit-field[open]")).to_have_count(0)
            editors = page.locator(".url-filters-grid > details")
            expect(editors).to_have_count(2)
            allow, deny = editors.all()
            expect(deny.locator(":scope > summary")).to_contain_text("Always exclude")
            expect(allow.locator(":scope > summary")).to_contain_text("Limit crawl to")
            expect(allow.locator(".rule-summary")).to_have_text("All URLs")
            expect(deny.locator(".rule-summary")).to_have_text("16 rules")
            expect(deny.locator(".config-rule-builder")).to_be_hidden()
            expect(allow.locator(".config-rule-builder")).to_be_hidden()
            one_hop.check()
            expect(limits).to_have_js_property("open", True)
            deny.locator(":scope > summary").click()
            expect(deny.locator(".config-rule-builder")).to_be_visible()
            persona = page.locator('[name="persona"]')
            persona.select_option("Anonymous")
            expect(deny.locator('[role="switch"][aria-checked="true"]')).to_have_count(16)
            expect(deny.get_by_role("switch", name="Gmail", exact=True)).to_be_checked()
            persona.select_option("Default")
            expect(deny.locator('[role="switch"][aria-checked="true"]')).to_have_count(16)
            deny.get_by_role("button", name="Clear defaults (16)").click()
            expect(deny.locator('[role="switch"][aria-checked="true"]')).to_have_count(0)
            deny.get_by_role("button", name="Use defaults (16)").click()
            expect(deny.locator('[role="switch"][aria-checked="true"]')).to_have_count(16)
            expect(deny.get_by_role("switch", name="Banking & payments")).to_be_checked()
            search = deny.get_by_role("searchbox")
            expect(deny.locator('.config-preset-list a[target="_blank"]')).to_have_count(31)
            search.fill("mail.google.com")
            source = deny.locator(".config-preset-list a:visible")
            expect(source).to_have_count(1)
            expect(source).to_contain_text("4 sites · mail.google.com")
            expect(source).to_have_attribute(
                "href",
                re.compile(r"^https://github\.com/ArchiveBox/archivebox-browser-extension/blob/[^/]+/src/lib/urlPresets\.ts#L\d+"),
            )
            expect(deny.get_by_role("switch", name="Gmail")).to_be_visible()
            source.hover()
            expect(source).to_have_css("text-decoration-line", "underline")
            search.click()
            page.keyboard.press("Tab")
            page.keyboard.press("Tab")
            expect(source).to_be_focused()
            expect(source).to_have_css("text-decoration-line", "none")
            search.fill("")
            allow.locator(":scope > summary").click()
            allow.get_by_role("button", name="Use defaults (4)").click()
            expect(allow.locator(".config-rule-raw")).to_have_value("preset:wikipedia\npreset:github\npreset:hackerNews\npreset:archive")
            page.locator('[name="url"]').fill(
                "https://github.com/ArchiveBox/ArchiveBox\nhttps://mail.google.com/mail/u/0/\nhttps://arxiv.org/",
            )
            expect(page.locator(".detected-url-allowlisted .detected-url-value")).to_have_text("https://github.com/ArchiveBox/ArchiveBox")
            expect(page.locator(".detected-url-denied .detected-url-value")).to_have_text("https://mail.google.com/mail/u/0/")
            expect(page.locator(".detected-url-filtered .detected-url-value")).to_have_text("https://arxiv.org/")
            for editor in (allow, deny):
                expect(editor.locator(".config-rule-defaults")).to_have_text(
                    "Some URLs like (CSS, JS, fonts, etc.) are always automatically excluded, edit the default list in your Persona config",
                )
            with page.expect_popup() as popup:
                deny.get_by_role("link", name="edit the default list in your Persona config", exact=True).click()
            # The popup opens while the settings form is still parsing. Its
            # DOMContentLoaded handlers reveal the linked field and load its presets.
            popup.value.wait_for_load_state("domcontentloaded")
            linked = popup.value.locator('.config-url-rules:has([data-config-key="DISCOVERED_URL_DENYLIST"])')
            expect(linked.locator("[data-rule-entries]")).to_be_in_viewport()
            expect(linked.get_by_role("tab", name="Normal")).to_have_attribute("aria-selected", "true")
            linked.get_by_role("tab", name="Regex").click()
            exclusions = linked.locator("[data-rule-regex]")
            expect(exclusions).to_be_in_viewport()
            expect(exclusions).to_have_value(re.compile("woff"))
            popup.value.close()
            allow.get_by_role("button", name="Clear defaults (4)").click()
            allow.locator(":scope > summary").click()
            deny.get_by_role("button", name="Clear defaults (16)").click()
            page.locator('[name="url"]').fill("https://example.com/docs/article")
            page.set_viewport_size({"width": 375, "height": 812})
            more_depths.click()
            expect(page.locator("#more-depths")).to_be_hidden()
            expect(page.get_by_role("radio", name="+3", exact=True)).to_be_visible()
            expect(page.get_by_role("radio", name="+4", exact=True)).to_be_visible()
            expect(one_hop).to_be_checked()
            # Check the rendered text, since a fixed-height button can still wrap.
            controls = page.locator(".depth-controls")
            assert controls.evaluate("el => el.scrollWidth <= el.clientWidth")
            assert controls.locator("label > span, #whole-domain").evaluate_all("""labels => labels.every(label => {
                const range = document.createRange();
                range.selectNodeContents(label);
                return range.getClientRects().length === 1;
            })""")
            page.set_viewport_size({"width": 1440, "height": 1100})
            for hops in (2, 3, 4, 1):
                limits.locator(":scope > summary").click()
                expect(limits).to_have_js_property("open", False)
                page.get_by_role("radio", name=f"+{hops}" if hops > 1 else "+1 hop out", exact=True).check()
                expect(limits).to_have_js_property("open", True)
                if hops != 2:
                    deny.locator(":scope > summary").click()
                expect(deny.locator(".config-rule-builder")).to_be_visible()
                expect(allow.locator(".config-rule-builder")).to_be_hidden()
                expect(page.locator("#depth-help")).to_be_visible(visible=hops > 1)
                if hops > 1:
                    expect(page.locator("#depth-help")).to_have_text(f"Includes pages up to {hops} clicks away.")
                deny.locator(":scope > summary").click()
                expect(deny.locator(".config-rule-builder")).to_be_hidden()
            expect(page.locator("#filter-summary")).to_have_text("1 hop")
            expect(page.locator("#more-depths")).to_be_hidden()
            expect(page.get_by_role("radio", name="+3", exact=True)).to_be_visible()
            four = page.get_by_role("radio", name="+4", exact=True)
            four_label = page.locator('#id_depth input[value="4"] + span')
            selected = page.locator("#id_depth input:checked + span").evaluate("el => getComputedStyle(el).backgroundColor")
            whole_domain.click()
            expect(whole_domain).to_have_attribute("aria-pressed", "true")
            expect(whole_domain).to_have_css("background-color", selected)
            expect(four_label).not_to_have_css("background-color", selected)
            expect(four).to_be_checked()
            assert page.locator("#add-form").evaluate("form => new FormData(form).getAll('depth')") == ["4"]
            # A click on the already checked +4 radio doesn't fire change.
            four.click()
            expect(whole_domain).to_have_attribute("aria-pressed", "false")
            expect(four_label).to_have_css("background-color", selected)
            expect(whole_domain).not_to_have_css("background-color", selected)
            whole_domain.click()
            whole_domain.click()
            expect(whole_domain).to_have_attribute("aria-pressed", "true")
            expect(four).to_be_checked()
            expect(page.locator('[name="url"]')).to_have_value("https://example.com/docs/article\nhttps://example.com/sitemap.xml")
            same_domain = page.locator('[name="url_filters_same_domain_only"]')
            expect(same_domain).to_be_checked()
            expect(allow.locator(".config-rule-raw")).to_have_value(re.compile(r"example\\\.com"))
            expect(deny.locator(":scope > summary")).to_contain_text("If a URL matches both lists, it’s excluded.")
            result = page.locator(".detected-url-item").first
            url_button = result.get_by_role("button", name="URL", exact=True)
            url_button.click()
            expect(result.locator(".detected-url-message")).to_have_text("In scope, but explicitly excluded.")
            expect(page.locator("#detected-urls-summary")).to_contain_text("2 total")
            expect(result.locator(".detected-url-controls")).to_contain_text("Remove exclusion")
            url_button.click()
            expect(result).to_have_class(re.compile("detected-url-allowlisted"))
            expect(deny.locator(".config-rule-raw")).to_have_value("")
            same_domain.uncheck()
            one_hop.check()
            expect(whole_domain).to_have_attribute("aria-pressed", "false")
            allow.locator(":scope > summary").click()
            expect(allow.locator(".config-rule-builder")).to_be_visible()
            expect(allow.locator("[data-rule-regex]")).to_be_hidden()
            expect(deny.locator(".config-rule-builder")).to_be_hidden()
            expect(allow.get_by_role("button", name=re.compile("Add rules|Replace rules"))).to_have_count(0)
            entries = allow.locator("[data-rule-entries]")
            entries.fill("*.example.com")
            expect(allow.locator(".config-rule-raw")).to_have_value(re.compile(r"^\(\?i:\^https\?://"))
            initial = allow.locator(".config-rule-raw").input_value()
            entries.fill("*.example.com\nhttps://example.org/docs/*")
            expect(allow.locator(".config-rule-raw")).to_have_value(re.compile(r"example\\\.org"))
            allowed_rules = allow.locator(".config-rule-raw").input_value()
            assert allowed_rules.startswith(initial + "\n")
            assert len(allowed_rules.splitlines()) == 2
            allow.get_by_role("tab", name="Normal").press("ArrowRight")
            expect(allow.get_by_role("tab", name="Regex")).to_be_focused()
            expect(allow.locator(".config-rule-builder")).to_be_hidden()
            expect(allow.locator("[data-rule-regex]")).to_be_visible()
            expect(allow.locator("[data-rule-regex]")).to_have_value(allowed_rules)
            deny.locator(":scope > summary").click()
            expect(deny.locator(".config-rule-builder")).to_be_visible()
            expect(deny.locator("[data-rule-regex]")).to_be_hidden()
            deny.get_by_role("tab", name="Regex").click()
            deny.locator("[data-rule-regex]").fill("/blocked")
            expect(page.locator("#filter-summary")).to_have_text("1 hop · 2 scope rules · 1 exclusion")
            deny.locator(":scope > summary").click()
            expect(deny.locator("[data-rule-regex]")).to_be_hidden()
            expect(allow.locator("[data-rule-regex]")).to_be_visible()
            allow.locator(".config-rule-preview summary").click()
            allow.locator("[data-rule-urls]").fill("https://a.example.com/ok\nhttps://example.com/blocked\nhttps://elsewhere.test/")
            allow.get_by_role("button", name="Test URLs", exact=True).click()
            expect(allow.locator(".config-rule-results strong")).to_have_text(["Included", "Excluded", "Excluded"])

            expect(limits.locator(".crawl-limit-grid")).to_be_visible()
            parallel = limits.locator(".crawl-limit-field").filter(has=page.locator(".config-concurrency"))
            parallel.locator("summary").click()
            concurrency = page.locator(".config-concurrency")
            limit = concurrency.locator(".config-concurrency-value")
            canonical_limit = page.locator('[name="crawl_max_concurrent_snapshots"]')
            limit.fill("48")
            expect(concurrency.locator("[data-concurrency-slider]")).to_have_attribute("max", "48")
            limit.fill("0")
            expect(canonical_limit).to_have_value("0")
            expect(limit).to_be_empty()
            limit.fill("48")
            expect(canonical_limit).to_have_value("48")
            expect(parallel.locator(".limit-value")).to_have_text("48")
            assert require(allow.locator("[data-rule-regex]").bounding_box())["height"] < 160
            allow.get_by_role("tab", name="Normal").click()
            expect(allow.locator("[data-rule-entries]")).to_have_value("*.example.com\nhttps://example.org/docs/*")
            expect(allow.locator("[data-rule-regex]")).to_be_hidden()
            assert require(allow.locator("[data-rule-entries]").bounding_box())["height"] < 120
            assert (
                require(concurrency.bounding_box())["x"] + require(concurrency.bounding_box())["width"]
                <= require(page.viewport_size)["width"]
            )
            if artifact_dir := os.environ.get("ABX_SETTINGS_ARTIFACT_DIR"):
                artifacts = Path(artifact_dir)
                artifacts.mkdir(parents=True, exist_ok=True)
                page.get_by_role("heading", name="Add URLs to Your Archive", exact=True).click()
                page.screenshot(path=str(artifacts / "add.png"), full_page=True)
            allow.get_by_role("switch", name="Research & papers").click()
            expect(allow.get_by_role("button", name="Remove Research & papers")).to_be_visible()
            deny.locator(":scope > summary").click()
            deny.get_by_role("switch", name="Gmail", exact=True).click()
            expect(deny.locator(".config-rule-raw")).to_have_value("/blocked\npreset:gmail")
            expect(deny.locator("[data-rule-regex]")).to_have_value("/blocked")
            # Opening Add and editing its rules never opens the folder picker.
            assert not folder_requests, folder_requests
            page.locator("#more-options > summary").click()
            page.locator('[name="start_paused"]').check()
            page.locator('#add-form button[type="submit"]').click()
            page.wait_for_url(re.compile(r"/admin/crawls/crawl/"))
            browser.close()
        saved = run_archivebox_cmd(
            [
                "manage",
                "shell",
                "-c",
                "import json; from archivebox.crawls.models import Crawl; c=Crawl.objects.latest('created_at'); print(json.dumps({'config': c.config, 'status': c.status}))",
            ],
            cwd=root,
            timeout=60,
        )
        assert saved.returncode == 0, saved.stdout + saved.stderr
        result = json.loads(saved.stdout.strip().splitlines()[-1])
        assert result["config"]["URL_ALLOWLIST"] == allowed_rules + "\npreset:research"
        assert result["config"]["URL_DENYLIST"] == "/blocked\npreset:gmail"
        assert result["config"]["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 48
        assert result["status"] == "paused"
    finally:
        stop_archivebox_process(server)


def test_machine_plugin_toggles_and_discovery_chips_preserve_settings(initialized_archive, browser_runtime):
    root = initialized_archive
    create_admin_and_token(root)
    stdout, stderr, code = run_python_cwd(
        "import django; django.setup(); from archivebox.machine.models import Machine; "
        "machine=Machine.current(); machine.config.update(PLUGINS='wget, pdf', CRAWL_DISCOVERY_PLUGINS='parse_html_urls, parse_dom_outlinks'); "
        "machine.save(update_fields=['config']); print(machine.pk)",
        cwd=root,
    )
    assert code == 0, stderr
    machine_id = stdout.strip().splitlines()[-1]

    def stored():
        with sqlite3.connect(f"file:{root / 'index.sqlite3'}?mode=ro", uri=True) as connection:
            return json.loads(connection.execute("SELECT config FROM machine_machine WHERE id = ?", (machine_id,)).fetchone()[0])

    before = stored()
    port = get_free_port()
    server = start_archivebox_server(
        root,
        env=cli_env(BASE_URL=f"http://archivebox.localhost:{port}", BIND_ADDR=f"127.0.0.1:{port}"),
        port=port,
        log_name="plugin-chips-browser.log",
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            context = browser.new_context(viewport={"width": 1440, "height": 1100}, permissions=["clipboard-read", "clipboard-write"])
            page = context.new_page()
            base = f"http://admin.archivebox.localhost:{port}"
            page.goto(base + "/admin/login/")
            page.get_by_label("Username:", exact=True).fill("apitestadmin")
            page.get_by_label("Password:", exact=True).fill("testpass123")
            page.get_by_role("button", name="Log in", exact=True).click()
            page.goto(base + f"/admin/machine/machine/{machine_id}/change/")
            expect(page.locator('[data-config-key="PLUGINS"][name]')).to_have_count(0)
            expect(page.locator('.kv-key[value="PLUGINS"]')).to_have_count(0)
            discovery = page.locator(".config-plugin-list").filter(has=page.locator('[data-config-key="CRAWL_DISCOVERY_PLUGINS"][name]'))
            wget = page.get_by_role("switch", name="Enable wget from sidebar", exact=True)
            expect(wget).to_be_checked()
            expect(discovery.locator(".plugin-config-input")).to_have_value("parse_html_urls, parse_dom_outlinks")
            save = page.locator('button[name="_continue"]')
            save.click()
            expect(page.locator(".success")).to_be_visible()
            assert stored() == before, "An unrelated save must preserve stored CSV spacing"

            wget.uncheck()
            page.locator('[role="tab"][data-plugin="crawl_defaults"]').click()
            search = page.get_by_role("searchbox", name="Search plugin settings")
            search.fill("CRAWL_DISCOVERY_PLUGINS")
            discovery.locator('.config-plugin-chip[title="parse_dom_outlinks"] button').click()
            entry = discovery.locator(".config-plugin-autocomplete")
            expect(discovery.locator('datalist option[value="parse_txt_urls"]')).to_have_count(1)
            assert entry.get_attribute("list") == discovery.locator("datalist").get_attribute("id")
            entry.fill("parse_txt_urls")
            entry.press("Enter")
            expect(discovery.locator(".plugin-config-input")).to_have_value("parse_html_urls,parse_txt_urls")
            page.evaluate("navigator.clipboard.writeText('parse_dom_outlinks,parse_html_urls')")
            entry.focus()
            entry.press("ControlOrMeta+V")
            expect(discovery.locator(".plugin-config-input")).to_have_value("parse_html_urls,parse_txt_urls,parse_dom_outlinks")
            save.click()
            expect(page.locator(".success")).to_be_visible()
            expect(wget).not_to_be_checked()
            assert stored() == {
                **before,
                "WGET_ENABLED": False,
                "CRAWL_DISCOVERY_PLUGINS": "parse_html_urls,parse_txt_urls,parse_dom_outlinks",
            }

            page.locator('[role="tab"][data-plugin="crawl_defaults"]').click()
            search.fill("CRAWL_DISCOVERY_PLUGINS")
            expect(entry).to_be_visible()
            if artifact_dir := os.environ.get("ABX_SETTINGS_ARTIFACT_DIR"):
                artifacts = Path(artifact_dir)
                artifacts.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(artifacts / "system-plugins.png"), full_page=True)
            for _ in range(3):
                discovery.locator(".config-plugin-chip button").first.click()
            expect(discovery.locator(".plugin-config-input")).to_have_value("")
            search.fill("")
            wget.check()
            save.click()
            expect(page.locator(".success")).to_be_visible()
            expect(wget).to_be_checked()
            assert stored()["PLUGINS"] == before["PLUGINS"]
            assert stored().get("WGET_ENABLED", True) is True
            assert stored().get("CRAWL_DISCOVERY_PLUGINS", "") == ""
            browser.close()
    finally:
        stop_archivebox_process(server)


def test_settings_enable_plugin_outside_legacy_selection(initialized_archive, browser_runtime):
    root = initialized_archive
    create_admin_and_token(root)
    stdout, stderr, code = run_python_cwd(
        "import django, json; django.setup(); "
        "from archivebox.machine.models import Machine; from archivebox.personas.models import Persona; "
        "machine=Machine.current(); machine.config['PLUGINS']='wget, pdf'; machine.save(update_fields=['config']); "
        "persona=Persona.objects.create(name='Legacy Plugins', config={'PLUGINS': 'wget, pdf'}); "
        "print(json.dumps([str(machine.pk), str(persona.pk)]))",
        cwd=root,
    )
    assert code == 0, stderr
    machine_id, persona_id = json.loads(stdout.strip().splitlines()[-1])
    port = get_free_port()
    server = start_archivebox_server(
        root,
        env=cli_env(BASE_URL=f"http://archivebox.localhost:{port}", BIND_ADDR=f"127.0.0.1:{port}"),
        port=port,
        log_name="legacy-plugins-browser.log",
    )
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            base = f"http://admin.archivebox.localhost:{port}"
            page.goto(base + "/admin/login/")
            page.get_by_label("Username:", exact=True).fill("apitestadmin")
            page.get_by_label("Password:", exact=True).fill("testpass123")
            page.get_by_role("button", name="Log in", exact=True).click()

            for route, extra in (("personas/persona", f"persona=Persona.objects.get(pk={persona_id!r})"), ("machine/machine", "")):
                object_id = persona_id if extra else machine_id
                page.goto(base + f"/admin/{route}/{object_id}/change/")
                screenshot = page.get_by_role("switch", name="Enable screenshot from sidebar", exact=True)
                expect(screenshot).not_to_be_checked()
                screenshot.check()
                page.locator('button[name="_continue"]').click()
                expect(page.locator(".success")).to_be_visible()
                expect(screenshot).to_be_checked()

                stdout, stderr, code = run_python_cwd(
                    "import django, json; django.setup(); "
                    "from archivebox.config.common import get_config; "
                    "from archivebox.personas.models import Persona; "
                    "from archivebox.plugins.discovery import get_enabled_plugins; "
                    f"config=get_config({extra}); active=get_enabled_plugins(config=config); "
                    "print(json.dumps([config.PLUGINS, config.SCREENSHOT_ENABLED, 'screenshot' in active, 'ytdlp' in active]))",
                    cwd=root,
                )
                assert code == 0, stderr
                assert json.loads(stdout.strip().splitlines()[-1]) == ["wget,pdf,screenshot", True, True, False]
            browser.close()
    finally:
        stop_archivebox_process(server)
