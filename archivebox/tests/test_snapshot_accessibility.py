"""Rendered metadata and accessibility through real detail/list/form routes."""

from archivebox.tests import require
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from lxml.html import fromstring

from archivebox.core.models import ArchiveResult
from archivebox.core.routes_util import build_snapshot_files_url
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


def save_output(snapshot, plugin, name, content, mimetype):
    path = Path(snapshot.output_dir) / plugin / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status="succeeded",
        output_str=name,
        output_files={name: {"size": path.stat().st_size, "mimetype": mimetype}},
    )


def detail(client, snapshot):
    response = client.get(snapshot.get_absolute_url() + "/index.html", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200, response.content[:500]
    return fromstring(response.content.decode())


def test_outer_snapshot_page_does_not_restore_remote_outputs(client, snapshot, settings, tmp_path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.config import CONSTANTS
    from archivebox.storage.models import File

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 1024 * 1024
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    save_output(
        snapshot,
        "readability",
        "content.html",
        (Path(__file__).parent / "fixtures/crontab-resources/page.html").read_bytes(),
        "text/html",
    )
    save_output(snapshot, "seo", "seo.json", json.dumps({"og:title": "crontab guru"}), "application/json")
    for name in ("seo/seo.json", "readability/content.html"):
        path = snapshot.output_dir / name
        key = path.relative_to(CONSTANTS.ARCHIVE_DIR)
        remote = tmp_path / "bucket" / key
        remote.parent.mkdir(parents=True, exist_ok=True)
        File.objects.bulk_create([File(snapshot=snapshot, path=key.as_posix(), size=path.stat().st_size)])
        path.replace(remote)
    with CaptureQueriesContext(connection) as queries:
        soup = detail(client, snapshot)
    assert soup.xpath('//*[@data-output-path="readability/content.html"]')
    assert not [q["sql"] for q in queries if File._meta.db_table in q["sql"]]
    assert not (snapshot.output_dir / "seo/seo.json").exists()
    assert not (snapshot.output_dir / "readability/content.html").exists()


@pytest.mark.parametrize("reader", ["mercury", "defuddle", "readability"])
def test_article_card_selects_saved_header(client, snapshot, reader):
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    result = save_output(
        snapshot,
        reader,
        "content.html",
        (Path(__file__).parent / "fixtures/crontab-resources/page.html").read_bytes(),
        "text/html",
    )
    assert not detail(client, snapshot).xpath('//*[@id="snapshot-article"]')
    save_output(
        snapshot,
        "seo",
        "seo.json",
        json.dumps({"og:title": "crontab guru", "article:published_time": "2024-02-26T23:00:00-08:00"}),
        "application/json",
    )
    (snapshot.output_dir / reader / "article.json").write_text("{}")
    result.output_files["article.json"] = {"size": 2, "mimetype": "application/json"}
    result.save(update_fields=["output_files"])
    save_output(snapshot, "htmltotext", "htmltotext.txt", "crontab guru", "text/plain")
    assert not detail(client, snapshot).xpath('//*[@id="snapshot-article"]')
    root = urlsplit(build_snapshot_files_url(str(snapshot.pk)))

    def preview(path, mode):
        response = client.get(root.path + path, {"previewer": mode}, HTTP_HOST=root.netloc, HTTP_SEC_FETCH_DEST="iframe")
        assert response.status_code == 200
        body = b"".join(response.streaming_content) if response.streaming else response.content
        return fromstring(body).xpath('//*[@id="snapshot-article"]')

    header = preview(f"{reader}/content.html", "article")
    assert len(header) == 1
    assert header[0].xpath("string(.//h2)") == "crontab guru"
    assert header[0].xpath("string(.//time)") == "2024-02-26"
    assert header[0].xpath("string(.//time/@datetime)") == "2024-02-26"
    assert not preview(f"{reader}/content.html", "source")
    assert not preview(f"{reader}/article.json", "article")
    assert not preview("htmltotext/htmltotext.txt", "article")


def test_snapshot_thread_metadata(client, snapshot):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    assert snapshot.permissions == "public"
    thread = {"url": snapshot.url, "comment": [{"text": "Saved reply"}]}
    capture = save_output(snapshot, "github", "DiscussionForumPosting.jsonld", json.dumps(thread), "application/ld+json")
    url = snapshot.get_absolute_url() + "/index.html"

    def metadata(path):
        return client.get(url, {"preview_metadata": path}, HTTP_HOST=WEB_TEST_HOST)

    response = metadata("github/DiscussionForumPosting.jsonld")
    assert response.status_code == 200
    assert response.json() == thread
    assert response["X-Content-Type-Options"] == "nosniff"
    assert metadata("github/absent.json").status_code == 404
    save_output(snapshot, "wget", "data.json", json.dumps(thread), "application/json")
    assert metadata("wget/data.json").status_code == 404
    # A provider's thread remains browsable even without a page graph.
    assert detail(client, snapshot).xpath('//*[@data-output-path="github/DiscussionForumPosting.jsonld"]')
    selection = urlsplit(build_snapshot_files_url(str(snapshot.pk), browse_selection="jsonld"))
    listing = client.get(selection.path + "?" + selection.query, HTTP_HOST=selection.netloc)
    assert listing.status_code == 200
    assert b"github/DiscussionForumPosting.jsonld" in listing.content and b"wget/data.json" not in listing.content
    options = client.get(selection.path + "github/DiscussionForumPosting.jsonld?preview=options", HTTP_HOST=selection.netloc)
    assert options.json()[0] == {"name": "discussions", "label": "Discussions", "plugin": True}
    assert {"name": "jsonld", "label": "JSON-LD", "plugin": True} in options.json()
    capture.status = "failed"
    capture.save(update_fields=["status"])
    assert metadata("github/DiscussionForumPosting.jsonld").status_code == 404
    capture.status = "succeeded"
    capture.save(update_fields=["status"])
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save()
    assert snapshot.permissions == "private"
    assert metadata("github/DiscussionForumPosting.jsonld").status_code != 200


def test_snapshot_social_metadata(client, snapshot):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.title = "Saved title"
    snapshot.save()
    seo = {
        "og:title": 'Article "title" & more',
        "og:description": "<b>Readable</b> &amp; useful",
        "canonical": "https://unrelated.example/",
    }
    save_output(snapshot, "seo", "seo.json", json.dumps(seo), "application/json")
    image = (Path(__file__).parents[1] / "templates/static/archive.png").read_bytes()
    save_output(snapshot, "screenshot", "screenshot.png", image, "image/png")
    soup = detail(client, snapshot)
    assert soup.xpath('//link[@rel="canonical"]/@href')[0] == snapshot.url
    assert soup.xpath('//meta[@property="og:title"]/@content')[0] == seo["og:title"]
    assert soup.xpath('//meta[@property="og:description"]/@content')[0] == "Readable & useful"
    assert soup.xpath('//meta[@property="og:url"]/@content')[0].startswith("http://web.archivebox.localhost:")
    assert soup.xpath('//meta[@name="twitter:card"]/@content')[0] == "summary_large_image"
    image_url = soup.xpath('//meta[@property="og:image"]/@content')[0]
    parsed = urlsplit(image_url)
    response = client.get(parsed.path + "?" + parsed.query, HTTP_HOST=parsed.netloc)
    assert response.status_code == 200
    assert response["Content-Type"].startswith("image/png")
    assert b"".join(response.streaming_content) == image
    assert soup.xpath('//iframe[@id="main-frame"]/@title')[0]
    assert soup.xpath('//main | //*[@role="main"]')
    assert soup.xpath('//h1 | //*[@role="heading"][@aria-level="1"]')
    assert soup.xpath("//a[@download]/@aria-label")[0].startswith("Download ")


def test_social_metadata_reads_only_needed_artifacts(client, snapshot):
    from abx_plugins.plugins.base import filesystem
    from abx_plugins.plugins.seo import cards

    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    save_output(snapshot, "seo", "seo.json", json.dumps({"og:title": "SEO title", "og:description": "SEO description"}), "application/json")
    save_output(
        snapshot,
        "readability",
        "Article.jsonld",
        json.dumps({"@type": "Article", "headline": "Unused title", "description": "Unused description"}),
        "application/json",
    )
    image = (Path(__file__).parents[1] / "templates/static/archive.png").read_bytes()
    save_output(snapshot, "screenshot", "screenshot.png", image, "image/png")
    root = Path(snapshot.output_dir)
    reads, root_resolutions, checked_files = [], [], []
    containment_modules = {cards.__name__, filesystem.__name__}

    def observe(frame, event, arg):
        module = frame.f_globals.get("__name__")
        # Title fallback also uses the contained reader. Count only calls made
        # for SEO metadata so that unrelated output reads stay outside this budget.
        caller = frame
        while caller is not None and caller.f_globals.get("__name__") != cards.__name__:
            caller = caller.f_back
        if caller is None:
            return
        if event == "c_call" and arg is os.fstat and module == filesystem.__name__:
            checked_files.append(frame.f_locals["relative"])
        if event != "call":
            return
        if module == cards.__name__ and frame.f_code.co_name == "read":
            reads.append(frame.f_locals["path"])
        caller = frame.f_back
        if caller is None:
            return
        caller_module = caller.f_globals.get("__name__")
        if frame.f_code.co_name == "resolve" and caller_module in containment_modules and frame.f_locals.get("self") == root:
            root_resolutions.append(root)
        if frame.f_code.co_name == "stat" and caller_module == filesystem.__name__:
            checked_files.append(caller.f_locals["relative"])

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        soup = detail(client, snapshot)
    finally:
        sys.setprofile(previous)
    assert soup.xpath('//meta[@property="og:title"]/@content') == ["SEO title"]
    assert soup.xpath('//meta[@property="og:description"]/@content') == ["SEO description"]
    assert soup.xpath('//meta[@property="og:image"]/@content')
    assert reads == ["seo/seo.json"]
    # Linux validates each pinned descriptor without resolving the root by
    # path; the portable path resolves that root once for both artifacts.
    uses_pinned_descriptors = hasattr(os, "O_PATH") and Path("/proc/self/fd").is_dir()
    assert root_resolutions == ([] if uses_pinned_descriptors else [root])
    assert checked_files == [Path("seo/seo.json"), Path("screenshot/screenshot.png")]


@pytest.mark.parametrize("target", ["inside", "outside", "empty", "directory", "missing"])
def test_social_image_checks_current_contained_file(client, snapshot, tmp_path, target):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    image = (Path(__file__).parents[1] / "templates/static/archive.png").read_bytes()
    save_output(snapshot, "screenshot", "screenshot.png", image, "image/png")
    source = Path(snapshot.output_dir) / "screenshot/screenshot.png"
    source.unlink()
    if target in {"inside", "outside"}:
        destination = (source.parent if target == "inside" else tmp_path) / "saved.png"
        destination.write_bytes(image)
        source.symlink_to(destination)
    elif target == "empty":
        source.touch()
    elif target == "directory":
        source.mkdir()
    soup = detail(client, snapshot)
    urls = soup.xpath('//meta[@property="og:image"]/@content')
    if target == "inside":
        assert len(urls) == 1
        parsed = urlsplit(urls[0])
        response = client.get(parsed.path + "?" + parsed.query, HTTP_HOST=parsed.netloc)
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == image
    else:
        assert not urls
        assert soup.xpath('//meta[@name="twitter:card"]/@content') == ["summary"]


@pytest.mark.parametrize("seo_content", ["{broken", "[]", '{"description": {"wrong": "type"}}'])
def test_metadata_falls_back_to_saved_article(client, snapshot, seo_content):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.title = "Saved title"
    snapshot.save()
    save_output(snapshot, "seo", "seo.json", seo_content, "application/json")
    save_output(
        snapshot,
        "readability",
        "Article.jsonld",
        json.dumps({"@type": "Article", "headline": "Article title", "description": "Article excerpt"}),
        "application/json",
    )
    soup = detail(client, snapshot)
    assert soup.xpath('//meta[@property="og:description"]/@content')[0] == "Article excerpt"
    assert soup.xpath('//meta[@property="og:title"]/@content')[0] == "Article title"
    assert not soup.xpath('//meta[@property="og:image"]')
    assert soup.xpath('//meta[@name="twitter:card"]/@content')[0] == "summary"


def test_plain_text_metadata_and_private_access(client, snapshot):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.save()
    save_output(snapshot, "htmltotext", "htmltotext.txt", "A useful article.\n\n" + "More words. " * 100, "text/plain")
    soup = detail(client, snapshot)
    description = soup.xpath('//meta[@property="og:description"]/@content')[0]
    assert description.startswith("A useful article. More words.")
    assert len(description) <= 300
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save()
    response = client.get(snapshot.get_absolute_url() + "/index.html", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code in (302, 403, 404)
    assert b"A useful article" not in response.content


def test_admin_landmarks_and_magnification(admin_client):
    from django.test import Client

    for session, path in ((Client(), "/admin/login/"), (admin_client, "/admin/"), (admin_client, "/admin/core/snapshot/")):
        response = session.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        soup = fromstring(response.content.decode())
        assert len(soup.xpath('//main | //*[@role="main"]')) == 1
        viewport = soup.xpath('//meta[@name="viewport"]/@content')[0]
        assert "user-scalable=no" not in viewport and "maximum-scale" not in viewport
        assert not soup.xpath("//img[not(@alt)]")


def test_main_form_accessible_names(admin_client):
    for path in ("/admin/core/snapshot/", "/admin/personas/persona/add/", "/add/"):
        response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST, follow=True)
        assert response.status_code == 200
        soup = fromstring(response.content.decode())
        if search := soup.xpath('//*[@id="searchbar"]'):
            assert search[0].get("aria-label") or soup.xpath('//label[@for="searchbar"]')
        assert not soup.xpath('//*[@role="submit"]')


@pytest.mark.django_db(transaction=True)
def test_browser_accessibility_tree_and_keyboard(snapshot, admin_user, live_server, browser_runtime, tmp_path):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.plugins.discovery import get_plugin_catalog

    port = urlsplit(live_server.url).port
    base = f"http://archivebox.localhost:{port}"
    set_machine_config(BASE_URL=base, PUBLIC_INDEX=True)
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.title = "Accessibility test article"
    snapshot.save()
    save_output(snapshot, "htmltotext", "htmltotext.txt", "Accessible archived article", "text/plain")
    save_output(
        snapshot,
        "seo",
        "seo.json",
        json.dumps({"title": "Accessible article", "description": "Article description"}),
        "application/json",
    )
    admin_user.set_password("accessibility-test-password")
    admin_user.save()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("accessibility-test-password")
            page.locator('input[type="submit"]').click()
            page.wait_for_url("**/admin/")
            cdp = page.context.new_cdp_session(page)
            routes = [
                ("admin", "/admin/core/snapshot/"),
                ("admin", "/admin/core/snapshot/grid/"),
                ("web", "/public/"),
                ("admin", "/add/"),
                ("admin", "/admin/personas/persona/add/"),
                ("web", snapshot.get_absolute_url() + "/index.html"),
            ]
            for host, path in routes:
                response = page.goto(f"http://{host}.archivebox.localhost:{port}{path}", wait_until="networkidle")
                assert response is not None
                assert response.status == 200, (path, response.status)
                tree = cdp.send("Accessibility.getFullAXTree")["nodes"]
                controls = [
                    node
                    for node in tree
                    if not node.get("ignored")
                    and node.get("role", {}).get("value")
                    in {"button", "textbox", "combobox", "checkbox", "link", "switch", "tab", "searchbox"}
                ]
                unnamed = [
                    {
                        "role": node["role"]["value"],
                        "html": cdp.send("DOM.getOuterHTML", {"backendNodeId": node["backendDOMNodeId"]})["outerHTML"][:400],
                    }
                    for node in controls
                    if not node.get("name", {}).get("value", "").strip()
                ]
                assert not unnamed, (path, unnamed)
                assert any(node.get("role", {}).get("value") == "main" and not node.get("ignored") for node in tree), path
                if path == "/public/":
                    cover = page.locator(".files-icon-pile-cover").first
                    cover.focus()
                    popup = page.locator(".files-icon-pile-popup:visible")
                    expect(popup).to_have_count(1)
                    popup.locator("a").first.focus()
                    page.keyboard.press("Escape")
                    expect(cover).to_be_focused()
                    expect(popup).to_have_count(0)
                    expect(cover).to_have_attribute("aria-expanded", "false")
                if path == "/add/":
                    page.locator(".crawl-options > summary").filter(has_text="Crawl plugins").click()
                if path in ("/add/", "/admin/personas/persona/add/"):
                    # Switches sit next to tabs visually, but aren't options in the tablist.
                    nodes = cdp.send("Accessibility.getFullAXTree")["nodes"]
                    sidebar = next(
                        node
                        for node in nodes
                        if node.get("name", {}).get("value") == "Plugin settings" and node["role"]["value"] == "complementary"
                    )
                    switches = [
                        node
                        for node in nodes
                        if node["role"]["value"] == "switch" and node.get("name", {}).get("value", "").endswith(" from sidebar")
                    ]
                    assert switches and all(node["parentId"] == sidebar["nodeId"] for node in switches)
                    # The sidebar and every nested URL editor have independent selections.
                    for tablist in page.locator('#plugin-settings [role="tablist"]').all():
                        assert tablist.locator('[role="tab"][aria-selected="true"]').count() == 1
                    config = page.locator('.plugin-settings-tabs [role="tab"][aria-selected="true"]')
                    original = config.get_attribute("aria-controls")
                    config.focus()
                    page.keyboard.press("ArrowDown")
                    selected = config.get_attribute("aria-controls")
                    assert selected != original
                    assert page.locator(f"#{selected}").is_visible()
                    assert not page.locator(f"#{original}").is_visible()
                    page.keyboard.press("ArrowUp")
                    assert config.get_attribute("aria-controls") == original
                    assert page.locator(f"#{original}").is_visible()
            # Screen readers see the current output and named embedded viewer.
            toggle = page.locator(".header-toggle")
            if toggle.get_attribute("aria-expanded") == "false":
                toggle.click()
            stack = page.locator(".output-stack-article_text")
            stack.click()
            assert stack.get_attribute("aria-expanded") == "true"
            expect(page.locator(".stack-tray").get_by_role("heading", level=2).first).to_be_visible()
            preview = page.locator('.stack-tray .thumb-body a[target="preview"]').first
            preview.click()
            assert preview.get_attribute("aria-current") == "true"
            viewer = page.locator("#main-frame").content_frame
            # File previews embed the article previewer inside the plugin folder.
            if get_plugin_catalog()["htmltotext"].manifest.get("snapshot_files"):
                expect(viewer.locator("body")).to_have_attribute("data-layout", "preview")
                expect(viewer.locator("#entries .entry-name")).to_have_text(["../", "htmltotext.txt"])
                with page.expect_download() as download:
                    viewer.get_by_role("button", name="Download", exact=True).click()
                assert download.value.suggested_filename == "htmltotext.txt"
                assert download.value.path().read_text() == "Accessible archived article"
                viewer = viewer.frame_locator("#content iframe")
            viewer.get_by_role("article").filter(has_text="Accessible archived article").wait_for()
            # The folder owns the embedded toolbar. Check the viewer's own
            # raw link on the standalone page where that toolbar is visible.
            standalone = browser.new_page()
            output = viewer.locator("body").evaluate("body => body.ownerDocument.URL")
            standalone.goto(urlsplit(output)._replace(query="preview=1").geturl())
            expect(standalone.get_by_role("article")).to_have_text("Accessible archived article")
            expect(standalone.get_by_role("link", name="View raw", exact=True)).to_have_count(1)
            standalone.close()
            page.get_by_role("button", name="Collapse stack", exact=True).click()
            assert stack.get_attribute("aria-expanded") == "false"
            assert stack.evaluate("e => e === document.activeElement")
            assert require(page.locator("#main-frame").get_attribute("title")).startswith("Archived content:")
            (tmp_path / "accessibility-tree.json").write_text(json.dumps(cdp.send("Accessibility.getFullAXTree"), indent=2))
            page.screenshot(path=str(tmp_path / "snapshot-accessibility.png"))
        finally:
            browser.close()


def test_missing_artifacts_and_static_export_metadata(client, snapshot, tmp_path):
    snapshot.config = {**snapshot.config, "PERMISSIONS": "public"}
    snapshot.title = 'Saved "title" & text'
    snapshot.save()
    result = save_output(snapshot, "seo", "seo.json", '{"description":"must not escape snapshot root"}', "application/json")
    source = Path(snapshot.output_dir) / "seo/seo.json"
    outside = tmp_path / "outside.json"
    source.rename(outside)
    source.symlink_to(outside)
    soup = detail(client, snapshot)
    assert soup.xpath('//meta[@property="og:title"]/@content')[0] == snapshot.title
    assert soup.xpath('//meta[@property="og:description"]/@content')[0] == f"Archived snapshot of {snapshot.url}"
    source.unlink()
    result.status = "failed"
    result.save()
    soup = detail(client, snapshot)
    assert not soup.xpath('//meta[@property="og:image"]')
    snapshot.write_html_details(out_dir=tmp_path / "export")
    exported = fromstring((tmp_path / "export/index.html").read_text())
    assert exported.xpath('//link[@rel="canonical"]/@href') == [snapshot.url]
    assert not exported.xpath('//meta[@property="og:url"] | //meta[@property="og:image"]')


def test_plugin_ui_discovers_snapshot_head_fragments(snapshot):
    from django.template import Context, Template

    snapshot.title = "Plugin supplied title"
    snapshot.save()
    save_output(snapshot, "seo", "seo.json", '{"og:title":"Registered SEO fragment"}', "application/json")
    context = Context(snapshot.get_html_details_context())
    original_title = context["title"]
    discovered = Template('{% load core_tags %}{% plugin_ui "snapshot_head" %}').render(context)
    explicit = Template('{% load core_tags %}{% plugin_ui "base" "snapshot_head" %}{% plugin_ui "seo" "snapshot_head" %}').render(context)
    assert ".snapshot-card" in explicit
    assert discovered == explicit
    assert fromstring(discovered).xpath('//meta[@property="og:title"]/@content') == ["Registered SEO fragment"]
    assert context["title"] == original_title
    assert Template('{% load core_tags %}{% plugin_ui "nonexistent_slot" %}').render(context) == ""


def test_seo_presentation_uses_plain_snapshot_context(snapshot, django_assert_num_queries):
    from abx_plugins.plugins.seo.cards import template_context

    save_output(snapshot, "seo", "seo.json", '{"og:title":"Plain artifact title"}', "application/json")
    failed = save_output(snapshot, "htmltotext", "htmltotext.txt", "Failed capture text", "text/plain")
    failed.status = "failed"
    failed.save(update_fields=["status"])
    image = Path(snapshot.output_dir) / "capture.png"
    image.write_bytes((Path(__file__).parents[1] / "templates/static/archive.png").read_bytes())
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome_extension_viewport",
        status="succeeded",
        output_str="capture.png",
        output_files={"capture.png": {"size": image.stat().st_size, "mimetype": "image/png", "root_relative": True}},
    )
    context = snapshot.get_html_details_context()
    plain = json.loads(json.dumps({key: context[key] for key in ("url", "title", "output_dir", "output_files", "primary_preview_plugins")}))
    assert "htmltotext/htmltotext.txt" not in plain["output_files"]
    assert plain["output_files"]["capture.png"]["plugin"] == "chrome_extension_viewport"
    with django_assert_num_queries(0):
        metadata = template_context("snapshot_head", plain)["social"]
    assert metadata == {"title": "Plain artifact title", "description": f"Archived snapshot of {snapshot.url}", "image_path": "capture.png"}
