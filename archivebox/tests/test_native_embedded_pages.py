from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
import asyncio
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright
from playwright.sync_api import expect, sync_playwright


@pytest.mark.django_db(transaction=True)
def test_native_add_header_and_tip_dismissal(admin_user, live_server, browser_runtime, tmp_path):

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    base = live_server.url.replace("localhost", "admin.archivebox.localhost")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(
            viewport={"width": 402, "height": 874},
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) ArchiveBoxNative/iOS",
        )
        page.goto(base + "/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.goto(base + "/add/")
        expect(page.locator("#header .breadcrumbs")).to_have_text("Home › Create Crawl")
        expect(page.locator("#header #user-tools")).to_be_hidden()
        back = page.get_by_role("link", name="Back", exact=True)
        expect(back).to_have_attribute("href", "archivebox://back")
        logo = back.locator("img").bounding_box()
        assert logo is not None
        assert logo["x"] >= require(back.bounding_box())["x"] + 18
        label = page.locator(".persona-field label")
        expect(label.locator("small")).to_have_text("(logins & configuration profile)")
        assert label.get_attribute("for") == "id_persona"
        assert label.locator("small").evaluate("e => parseFloat(getComputedStyle(e).fontSize)") < label.evaluate(
            "e => parseFloat(getComputedStyle(e).fontSize)",
        )
        tip = page.locator(".crawl-explanation")
        expect(tip).to_be_visible()
        page.screenshot(path=str(tmp_path / "add-native-tip.png"))
        tip.get_by_role("button", name="Dismiss tip", exact=True).click()
        expect(tip).to_be_hidden()
        page.reload()
        expect(tip).to_be_hidden()
        # The native Back link must remain reachable while editing lower fields.
        page.locator("#add-form #submit").scroll_into_view_if_needed()
        expect(back).to_be_in_viewport()
        # Hide app segments and their separators, preserving model/detail links.
        for path, expected in (
            ("/admin/core/snapshot/", "Snapshots"),
            ("/admin/core/tag/add/", "Tags"),
            ("/admin/crawls/crawl/", "Crawl Jobs"),
        ):
            page.goto(base + path)
            crumbs = page.locator(".breadcrumbs")
            expect(crumbs).to_contain_text(expected)
            expect(crumbs.locator('a:is([href$="/admin/core/"], [href$="/admin/crawls/"])')).to_be_hidden()
            rendered = crumbs.inner_text()
            assert "Core" not in rendered
            assert "› ›" not in " ".join(rendered.split())
            assert rendered.count(expected) == 1
            if path == "/admin/core/snapshot/":
                heading = page.locator(".library-empty h2")
                expect(heading).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
                badge = heading.bounding_box()
                assert badge is not None
                # An unfiltered, empty library has no search help paragraph.
                # Measure the same usable line width directly, excluding the panel padding.
                panel = page.locator(".library-empty")
                expect(heading).to_have_text("No snapshots here yet")
                assert badge["width"] < panel.evaluate(
                    "el => el.clientWidth - parseFloat(getComputedStyle(el).paddingLeft) - parseFloat(getComputedStyle(el).paddingRight)",
                )
                expect(page.locator("#progress")).to_have_count(0)
                page.screenshot(path=str(tmp_path / "native-empty-library.png"))
                assert badge["x"] + badge["width"] / 2 == pytest.approx(require(page.viewport_size)["width"] / 2, abs=1)
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("platform", ["ios", "android", "browser", "desktop", "windows", "macos", "electron"])
def test_server_owns_native_header_and_progress(platform, admin_user, snapshot, live_server, browser_runtime, tmp_path):

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    # Started rows without a live worker are interrupted and leave the
    # monitor empty. Queue work through the same path as a user retry.
    assert snapshot.queue_for_extraction()
    # Requeuing refreshes the row. Resolve its owner before Playwright
    # starts an event loop in this thread.
    snapshot_url = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
    admin = f"http://admin.archivebox.localhost:{port}"
    user_agent = {
        "ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) ArchiveBoxNative/iOS",
        "android": "Mozilla/5.0 (Linux; Android 16) ArchiveBoxNative/Android",
        "browser": "Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X)",
        "desktop": "Mozilla/5.0 (X11; Linux x86_64)",
        "macos": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) ArchiveBoxNative/macOS",
        "electron": "Mozilla/5.0 (X11; Linux x86_64) Electron/45.0 ArchiveBoxNative/Electron",
        "windows": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ArchiveBoxNative/Windows",
    }[platform]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(
            viewport={"width": 1280 if platform in ("desktop", "windows", "macos", "electron") else 440, "height": 844},
            user_agent=user_agent,
            color_scheme="dark",
        )
        page.add_init_script(
            "window.webkit = {messageHandlers: {archiveBoxNativeHeader: {postMessage(value) { window.testNativeHeaderReady = value; }}}};",
        )
        page.goto(f"{admin}/admin/login/?next=/admin/domains/")
        theme = "light" if platform in ("browser", "desktop") else "dark"
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url("**/admin/domains/")
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        page.emulate_media(color_scheme="light")
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.emulate_media(color_scheme="dark")
        expect(page.locator("html")).to_have_attribute("data-theme", theme)
        monitor = page.locator("#progress-monitor")
        expect(monitor).to_have_count(1)
        if platform in ("browser", "desktop", "windows", "macos", "electron"):
            expect(monitor).to_be_visible()
            expect(page.locator("#branding a")).not_to_have_attribute("href", "archivebox://back")
            assert page.evaluate("window.testNativeHeaderReady") is None
            if platform in ("windows", "macos"):
                expect(page.locator("#header .breadcrumbs")).to_contain_text("Domains")
                expect(page.locator("#header .breadcrumbs")).to_be_visible()
                expect(page.locator('a[href="archivebox://back"]')).to_have_count(0)
        else:
            expect(monitor).to_be_hidden()
            if platform == "ios":
                back = page.get_by_role("link", name="Back", exact=True)
                expect(back).to_have_attribute("href", "archivebox://back")
                expect(back.locator("img")).to_be_visible()
                expect(page.locator("#header .breadcrumbs")).to_contain_text("Domains")
                assert page.evaluate("window.testNativeHeaderReady") == "ready"
                assert require(back.bounding_box())["height"] >= 44
        page.locator("#header").screenshot(path=str(tmp_path / f"domains-{platform}.png"))

        page.goto(snapshot_url, wait_until="domcontentloaded")
        if platform == "ios":
            back = page.get_by_role("link", name="Back", exact=True)
            expect(back).to_have_attribute("href", "archivebox://back")
            expect(back.locator("img")).to_be_visible()
            assert page.evaluate("window.testNativeHeaderReady") == "ready"
            url = page.locator(".header-url-text").bounding_box()
            logo = back.bounding_box()
            assert url is not None and logo is not None and logo["x"] < url["x"]
            assert back.locator("img").evaluate(
                """image => {
                    const logo = image.getBoundingClientRect();
                    return document.elementFromPoint(logo.x + logo.width / 2, logo.y + logo.height / 2)
                        ?.closest('a') === image.parentElement;
                }""",
            )
        else:
            expect(page.locator(".header-archivebox")).not_to_have_attribute("href", "archivebox://back")
        if platform in ("ios", "android"):
            expect(page.locator("#progress-monitor")).to_be_hidden()
        page.locator(".header-top").screenshot(path=str(tmp_path / f"snapshot-{platform}.png"))
        if platform in ("ios", "android", "windows", "macos", "electron"):
            page.goto(f"{admin}/admin/activity/")
            expect(page.locator("#progress-monitor")).to_be_visible()
            back = page.get_by_role("link", name="Back", exact=True)
            if platform == "ios":
                expect(back).to_have_attribute("href", "archivebox://back")
                assert page.evaluate("window.testNativeHeaderReady") == "ready"
            else:
                expect(back).to_have_count(0)
            page.locator("main").screenshot(path=str(tmp_path / f"activity-{platform}.png"))
            page.goto(f"{admin}/admin/core/snapshot/", wait_until="domcontentloaded")
            editor = page.get_by_role("combobox", name="Search snapshots")
            expect(editor).not_to_be_focused()
            assert page.evaluate("window.archiveBoxFocusSearch()") is True
            expect(editor).to_be_focused()
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("configured_single_domain_admin")
@pytest.mark.parametrize("path", ["/admin/core/snapshot/", "/add/"])
def test_native_header_is_ready_before_deferred_scripts(path, admin_user, live_server, browser_runtime, tmp_path):
    username = admin_user.username

    async def run():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=browser_runtime["chrome_args"],
            )
            page = await browser.new_page(
                viewport={"width": 390, "height": 844},
                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) ArchiveBoxNative/iOS",
            )
            await page.goto(live_server.url + "/admin/login/")
            await page.locator("#id_username").fill(username)
            await page.locator("#id_password").fill("testpassword")
            await page.get_by_role("button", name="Log in", exact=True).click()
            await page.add_init_script("""window.nativeHeaderFrames = [];
                let deferredScriptsFinished = false;
                document.addEventListener('DOMContentLoaded', () => { deferredScriptsFinished = true; }, {once: true});
                function sample() {
                    const header = document.querySelector('#header');
                    if (header && document.querySelector('#content') && performance.getEntriesByName('first-contentful-paint').length) {
                        if (!window.nativeHeaderFrames.length) {
                            window.nativeHeaderPaintedBeforeDeferred = !deferredScriptsFinished;
                        }
                        const state = JSON.stringify({height: header.getBoundingClientRect().height,
                            back: header.querySelector('a[aria-label="Back"]')?.getAttribute('href'),
                            crumbs: header.querySelector('.breadcrumbs')?.textContent.trim()});
                        if (window.nativeHeaderFrames.at(-1) !== state) window.nativeHeaderFrames.push(state);
                    }
                    requestAnimationFrame(sample);
                }
                requestAnimationFrame(sample);""")
            network = await page.context.new_cdp_session(page)
            await network.send("Network.setCacheDisabled", {"cacheDisabled": True})
            paused = asyncio.Event()
            held = []

            def hold_asset(event):
                held.append(event["requestId"])
                paused.set()

            network.on("Fetch.requestPaused", hold_asset)
            # Slow responses may reach CDP after the first paint. Keep the real
            # deferred asset held until both signals arrive, regardless of order.
            await network.send("Fetch.enable", {"patterns": [{"urlPattern": "*/record-picker.js", "requestStage": "Response"}]})
            await page.goto(live_server.url + path, wait_until="commit")
            await asyncio.gather(
                page.wait_for_function("window.nativeHeaderFrames.length > 0"),
                asyncio.wait_for(paused.wait(), timeout=30),
            )
            assert await page.evaluate("window.nativeHeaderPaintedBeforeDeferred") is True
            before = await page.evaluate("JSON.parse(window.nativeHeaderFrames[0])")
            await page.screenshot(path=str(tmp_path / "native-header-before-deferred.png"))
            for request_id in held:
                await network.send("Fetch.continueRequest", {"requestId": request_id})
            await network.send("Fetch.disable")
            await page.wait_for_load_state("load")
            await page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            assert before["height"] == 44
            assert before.get("back") == "archivebox://back"
            assert before.get("crumbs")
            assert await page.evaluate("window.nativeHeaderFrames.map(JSON.parse)") == [before]
            await page.screenshot(path=str(tmp_path / "native-header-after-deferred.png"))
            await browser.close()

    asyncio.run(run())
