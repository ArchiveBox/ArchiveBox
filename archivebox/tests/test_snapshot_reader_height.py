# ci-runner: hosted
# ci-workers: 1
# captured_page runs every plugin and caches the browser capture per process.
"""Article previewers use the snapshot page's scroller without changing saved bytes."""

from archivebox.tests import require
import gzip
import hashlib
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.db import connections
from playwright.sync_api import expect, sync_playwright

from archivebox.core.models import ArchiveResult
from archivebox.tests.conftest import captured_page, set_machine_config
from archivebox.tests.test_snapshot_accessibility import save_output


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("plugin", ["readability", "defuddle", "mercury"])
def test_article_card_is_visible_on_a_single_origin(snapshot, live_server, browser_runtime, plugin):
    set_machine_config(BASE_URL=live_server.url, UI_THEME="dark")
    snapshot.permissions = "public"
    # A saved bookmark opens a completed capture. Live progress can push the
    # reader offscreen, where the browser defers sandbox viewport updates.
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.save(update_fields=["permissions", "status"])
    root = Path(snapshot.output_dir) / plugin
    root.mkdir(parents=True)
    output = root / "content.html"
    shutil.copyfile(Path(__file__).parent / "fixtures/crontab-resources/page.html", output)
    original = output.read_bytes()
    save_output(snapshot, "seo", "seo.json", '{"og:title":"crontab guru"}', "application/json")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str=output.name,
        output_files={output.name: {"size": output.stat().st_size, "mimetype": "text/html"}},
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]))
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{live_server.url}{snapshot.get_absolute_url()}/index.html", wait_until="domcontentloaded")
            card = page.locator(".stack-cover").filter(has_text=plugin).first
            viewer = card.locator("iframe").content_frame.locator("iframe").content_frame
            reader = viewer.locator("#reader")
            # The initial about:blank body exists before the saved file loads.
            # Require the visible article itself before inspecting its sandbox.
            body = reader.content_frame.locator("body")
            expect(body).to_contain_text("crontab guru", use_inner_text=True)
            expect(reader.content_frame.locator("#snapshot-article")).to_have_count(0)
            expect(body).to_have_css("background-color", "rgb(30, 30, 30)")
            expect(body).to_have_css("color", "rgb(244, 240, 230)")
            # Single-origin hosting keeps saved content opaque to its parent.
            # The reader must remain visible without relying on DOM measurement
            # across that boundary or relaxing the sandbox to make it work.
            assert reader.evaluate("e => e.contentDocument === null")
            assert require(reader.bounding_box())["height"] >= 100
            # Old output bookmarks should enter the same file browser as a card click.
            page.goto(f"{live_server.url}{snapshot.get_absolute_url()}/index.html#{plugin}/content.html", wait_until="domcontentloaded")
            frame = page.locator("#main-frame")
            expect(frame).to_have_attribute("src", re.compile(r"files=1.*browse_focus=content.html.*previewer=article"))
            nested = frame.content_frame.locator('iframe[name="file-preview"]').content_frame.locator("#reader")
            expect(nested.content_frame.locator("body")).to_contain_text("crontab guru", use_inner_text=True)
            expect(page.locator("#snapshot-article")).to_have_count(0)
            header = nested.content_frame.locator("body > #snapshot-article")
            expect(header.locator("h2")).to_have_text("crontab guru")
            expect(header).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            assert header.evaluate("""element => {
                const rule = getComputedStyle(element, '::after');
                return parseFloat(rule.width) > 0 && parseFloat(rule.width) < element.clientWidth;
            }""")
            assert nested.evaluate("e => e.contentDocument === null")
            expect(frame).to_have_attribute("data-size-mode", "content")
            # The saved page has a script that fills in the current year.
            # Only the trusted height observer should be able to execute.
            expect(nested.content_frame.locator("#current-year")).to_have_text("")
            assert nested.content_frame.locator("html").evaluate("() => self.origin === 'null'")
            # The directory can report its own height before the reader
            # has relayed the document's first measurement.
            expect(nested).to_have_attribute("style", re.compile(r"height:"))
            height, viewport = nested.content_frame.locator("html").evaluate("root => [root.scrollHeight, innerHeight]")
            assert height <= viewport + 1
            assert output.read_bytes() == original
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("plugin", ["readability", "defuddle", "mercury"])
def test_article_previewer_height_grows_and_shrinks_without_nested_scrolling(snapshot, live_server, browser_runtime, plugin):
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", UI_THEME="dark")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    root = Path(snapshot.output_dir) / plugin
    root.mkdir(parents=True)
    fixtures = Path(__file__).parent / "fixtures"
    shutil.copyfile(captured_page(), root / "short.html")
    shutil.copyfile(fixtures / "crontab-resources/page.html", root / "tall.html")
    (root / "table.html").write_bytes(gzip.decompress((fixtures / "original-domain/front.html.gz").read_bytes()))
    original = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in root.iterdir()}
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="tall.html",
        output_files={path.name: {"size": path.stat().st_size, "mimetype": "text/html"} for path in root.iterdir()},
    )

    def select_primary_article(filename):
        try:
            result.output_str = filename
            result.save(update_fields=["output_str"])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            target = f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}/index.html"
            articles = {
                "tall.html": "crontab guru",
                "short.html": "Reading a tide table",
                "table.html": "Hacker News",
            }
            for filename in ("tall.html", "short.html", "table.html", "tall.html"):
                # Exercise the plugin reader for each primary article; subsidiary
                # HTML files intentionally use the generic saved-page viewer.
                writer.submit(select_primary_article, filename).result()
                page.goto(f"{target}#{plugin}/{filename}?preview=1", wait_until="domcontentloaded")
                viewer = page.locator("#main-frame").content_frame
                article = viewer.locator("#reader").content_frame
                expect(article.locator("body")).to_contain_text(articles[filename], use_inner_text=True)
                expect(viewer.locator("body")).to_have_css("background-color", "rgb(30, 30, 30)")
                expect(article.locator("body")).to_have_css("background-color", "rgb(30, 30, 30)")
                expect(article.locator("body")).to_have_css("color", "rgb(244, 240, 230)")
                viewer_frame = viewer.locator("html").element_handle().owner_frame()
                heights = []
                for width, height in ((1440, 900), (390, 844), (844, 390), (320, 700), (1440, 900)):
                    page.set_viewport_size({"width": width, "height": height})
                    article.locator("body").evaluate("() => document.fonts.ready")
                    assert viewer_frame is not None
                    viewer_frame.wait_for_function(
                        """width => {
                            const reader = document.getElementById('reader');
                            const article = reader.contentDocument;
                            return innerWidth === width && reader.contentWindow.innerWidth === width
                                && [document.documentElement, article.documentElement].every(root => root.scrollHeight <= root.clientHeight + 1)
                                && Math.abs(reader.getBoundingClientRect().height - Math.ceil(article.body.getBoundingClientRect().height)) <= 1;
                        }""",
                        arg=width,
                        polling=100,
                    )
                    assert article.locator("html").evaluate("e => e.scrollHeight <= e.clientHeight + 1"), (plugin, filename, width)
                    assert viewer.locator("html").evaluate("e => e.scrollHeight <= e.clientHeight + 1"), (plugin, filename, width)
                    assert article.locator("html").evaluate("e => e.scrollWidth <= e.clientWidth + 1"), (plugin, filename, width)
                    if filename == "table.html":
                        assert article.locator("table").count() > 0
                        assert article.locator("table").evaluate_all(
                            "tables => tables.every(t => getComputedStyle(t).overflow === 'visible')",
                        )
                    content_height = require(viewer.locator("body").bounding_box())["height"]
                    page.wait_for_function(
                        "expected => Math.abs(document.getElementById('main-frame').getBoundingClientRect().height - Math.max(expected, innerHeight * .4)) <= 1",
                        arg=content_height,
                    )
                    frame_height = require(page.locator("#main-frame").bounding_box())["height"]
                    assert frame_height >= content_height - 1
                    heights.append(frame_height)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert abs(heights[0] - heights[-1]) <= 1, heights
                stable = page.evaluate("""async () => {
                    const values = [];
                    for (let index = 0; index < 30; index++) {
                        await new Promise(requestAnimationFrame);
                        values.push(document.getElementById('main-frame').getBoundingClientRect().height);
                    }
                    return values;
                }""")
                assert max(stable) - min(stable) <= 1, stable
                if filename == "short.html":
                    assert heights[-1] < 500
                else:
                    assert heights[-1] > 900
            assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in root.iterdir()} == original
        finally:
            browser.close()
