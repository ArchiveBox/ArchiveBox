# ci-runner: hosted
# ci-workers: 1
# captured_page runs every plugin and caches the browser capture per process.
"""Generated text and image previews size the selected frame from real content."""

from archivebox.tests import require
import hashlib
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from archivebox.core.models import ArchiveResult
from archivebox.tests.conftest import captured_page, set_machine_config


@pytest.mark.django_db(transaction=True)
def test_text_and_image_preview_heights_follow_content(snapshot, live_server, browser_runtime):
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    root = Path(snapshot.output_dir) / "title"
    root.mkdir(parents=True)
    fixtures = Path(__file__).parent / "fixtures"
    shutil.copyfile(captured_page(), root / "short.txt")
    shutil.copyfile(fixtures / "crontab-resources/OFL.txt", root / "tall.txt")
    shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", root / "image.png")
    original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in root.iterdir()}
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="tall.txt",
        output_files={
            path.name: {"size": path.stat().st_size, "mimetype": "image/png" if path.suffix == ".png" else "text/plain"}
            for path in root.iterdir()
        },
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            console_messages = []
            page.on("console", lambda message: console_messages.append(message.text))
            shell = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
            measured = {}
            for filename in ("tall.txt", "short.txt", "image.png", "tall.txt"):
                page.goto(f"{shell}#title/{filename}?preview=1&raw=1", wait_until="domcontentloaded")
                viewer = page.locator("#main-frame").content_frame
                viewer.locator(".archivebox-image-preview img" if filename.endswith(".png") else ".archivebox-text-preview").wait_for()
                heights = []
                for width, height in ((1440, 900), (390, 844), (768, 1024), (844, 390), (320, 700), (1440, 900)):
                    page.set_viewport_size({"width": width, "height": height})
                    viewer.locator("body").evaluate(
                        "async () => { await document.fonts.ready; await Promise.all([...document.images].map(image => image.decode())); }",
                    )
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                    require(page.locator("#main-frame").element_handle().content_frame()).wait_for_function(
                        "minimum => Math.abs(innerHeight - Math.max(Math.ceil(document.body.getBoundingClientRect().height), minimum)) <= 1",
                        arg=height * 0.4,
                        polling=100,
                    )
                    assert viewer.locator("html").evaluate("e => e.scrollHeight <= e.clientHeight + 1"), (filename, width)
                    assert viewer.locator("html").evaluate("e => e.scrollWidth <= e.clientWidth"), (filename, width)
                    frame = page.locator("#main-frame").bounding_box()
                    assert frame is not None
                    assert frame["height"] >= require(viewer.locator("body").bounding_box())["height"] - 1
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    heights.append(frame["height"])
                assert abs(heights[0] - heights[-1]) <= 1, heights
                measured[filename] = heights[-1]
            assert "tide-table-loaded" not in console_messages
            assert measured["tall.txt"] > measured["short.txt"]
            assert measured["tall.txt"] > 900
            assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in root.iterdir()} == original
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_file_browser_embeds_the_same_wacz_and_source_as_direct_file_links(snapshot, live_server, browser_runtime):
    from abx_plugins import get_plugins_dir
    from abx_plugins.plugins.base.testing import install_required_binary_from_config

    # The WACZ viewer loads ui.js and its service worker from the installed
    # extension. A fresh browser installation alone has neither asset.
    install_required_binary_from_config(Path(get_plugins_dir()) / "archivewebpage", "archivewebpage", env=dict(os.environ))
    port = urlsplit(live_server.url).port
    # ReplayWeb.page reports readiness through JavaScript. Use the same
    # isolated subdomain mode as the range and browser-cache tests.
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    fixtures = Path(__file__).parent / "fixtures"
    root = snapshot.output_dir
    (root / "archivewebpage").mkdir(parents=True)
    (root / "responses/all").mkdir(parents=True)
    shutil.copyfile(fixtures / "memento/iframetest.wacz", root / "archivewebpage/archivewebpage.wacz")
    source = captured_page()
    shutil.copyfile(source, root / "responses/all/page.html")
    # A Responses gallery and the rendered HTML card can share this file.
    # The bare path still identifies the saved source, independent of either card.
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="all/page.html",
        output_files={"all/page.html": {"size": source.stat().st_size, "mimetype": "text/html"}},
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            shell = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html#"
            main = page.frame_locator("#main-frame")
            pane = main.frame_locator("#content iframe")
            page.goto(shell + "archivewebpage/?files=1")
            main.get_by_text("archivewebpage.wacz", exact=True).click()
            # ReplayWeb.page mounts only after the service worker has accepted
            # the WACZ index. Check its result, not just the outer iframe load.
            pane.locator("#replay-root").wait_for(state="attached")
            viewer = main.locator("#content iframe").element_handle().content_frame()
            assert viewer is not None
            viewer.wait_for_function("window.archiveboxReplayReady || window.archiveboxReplayError")
            assert not viewer.evaluate("window.archiveboxReplayError")
            expect(pane.locator("replay-web-page")).to_have_count(1)
            viewer_frame = next(frame for frame in page.frames if "/_static/w/" in frame.url)
            assert "Outside iframe" in viewer_frame.locator("body").inner_text()
            assert "preview=1" in require(main.locator("#content iframe").get_attribute("src"))
            with page.expect_download() as download:
                main.get_by_role("button", name="Download", exact=True).click()
            assert download.value.path().read_bytes() == (fixtures / "memento/iframetest.wacz").read_bytes()
            page.goto(shell + "responses/all/?files=1")
            main.get_by_text("page.html", exact=True).click()
            pre = pane.locator("pre.archivebox-text-preview")
            expect(pre.locator(".syntax-string").first).to_be_visible()
            assert pre.text_content() == source.read_text()
            assert not pre.locator("script").count()
            markup = pre.inner_html()
            page.goto(shell + "responses/all/page.html")
            expect(main.locator("pre.archivebox-text-preview")).to_be_visible()
            assert main.locator("pre.archivebox-text-preview").inner_html() == markup
        finally:
            browser.close()
