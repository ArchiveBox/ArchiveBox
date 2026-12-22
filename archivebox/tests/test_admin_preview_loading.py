"""Admin screenshot previews load after paint, including below the fold."""

import re
import shutil
from pathlib import Path

import pytest
from django.template import Context
from archivebox.tests.conftest import ADMIN_TEST_HOST
from archivebox.tests.test_snapshot_output_stacks import save_output

pytestmark = pytest.mark.django_db


def test_admin_preview_loader_uses_release_cache_key(admin_client):
    response = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    version = response.context["STATIC_CACHE_KEY"]
    assert f'/static/v/{version}/admin-snapshot-previews.js"' in response.content.decode()


def test_admin_thumbnail_uses_an_image_and_public_thumbnail_uses_the_card(snapshot):
    from archivebox.core.models import ArchiveResult
    from archivebox.core.templatetags.core_tags import snapshot_thumbnail

    output = snapshot.output_dir / "screenshot/capture.png"
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", output)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="screenshot/capture.png",
        output_files={"capture.png": {"size": output.stat().st_size, "mimetype": "image/png"}},
    )
    snapshot._snapshot_card_results = [result]
    snapshot._snapshot_thumbnail_result = result
    admin_html = str(snapshot_thumbnail(Context(), snapshot, admin=True))
    assert "<template data-admin-preview>" in admin_html
    assert "<img " in admin_html
    assert "screenshot/capture.png" in admin_html
    assert "<iframe" not in admin_html
    assert "snapshot-thumbnail-initial" in admin_html
    public_html = str(snapshot_thumbnail(Context(), snapshot))
    assert "<template data-admin-preview>" not in public_html
    assert f"_card/{result.pk}" in public_html
    assert 'sandbox="allow-scripts allow-same-origin"' in public_html


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["admin", "public"])
def test_thumbnail_card_covers_the_initial_only_when_it_has_content(snapshot, admin_user, live_server, browser_runtime, tmp_path, view):
    from urllib.parse import urlsplit
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}", "PUBLIC_INDEX": True}
    machine.save(update_fields=["config"])
    responses_snapshot = Snapshot.objects.create(
        url="https://rust-lang.org/",
        title="Captured responses",
        crawl=snapshot.crawl,
        config={"PERMISSIONS": "public"},
    )
    save_output(responses_snapshot, "responses")
    for host, available in (("mozilla.org", False), ("archive.org", True)):
        saved = Snapshot.objects.create(url=f"https://{host}/", title=host, crawl=snapshot.crawl, config={"PERMISSIONS": "public"})
        content = b'<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28"><rect width="28" height="28" fill="green"/></svg>'
        if available:
            output = saved.output_dir / "favicon/favicon.svg"
            output.parent.mkdir(parents=True)
            output.write_bytes(content)
        ArchiveResult.objects.create(
            snapshot=saved,
            plugin="favicon",
            status="succeeded",
            output_str="favicon.svg",
            output_files={"favicon.svg": {"size": len(content), "mimetype": "image/svg+xml"}},
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        if view == "admin":
            origin = f"http://admin.archivebox.localhost:{port}"
            page.goto(f"{origin}/admin/login/")
            page.locator('[name="username"]').fill(admin_user.username)
            page.locator('[name="password"]').fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
            target = f"{origin}/admin/core/snapshot/"
        else:
            target = f"http://archivebox.localhost:{port}/public/"
        page.goto(target)
        broken = page.get_by_role("img", name="Preview of mozilla.org", exact=True)
        working = page.get_by_role("img", name="Preview of archive.org", exact=True)
        responses = page.get_by_role("img", name="Preview of rust-lang.org", exact=True)
        if view == "admin":
            for thumbnail, initial in ((broken, "M"), (working, "A"), (responses, "R")):
                expect(thumbnail.locator("iframe, img")).to_have_count(0)
                expect(thumbnail.locator(".snapshot-thumbnail-initial")).to_have_text(initial)
            browser.close()
            return
        broken.scroll_into_view_if_needed()
        expect(broken.frame_locator("iframe").locator(".favicon-thumbnail")).to_have_count(0)
        expect(broken.locator(".snapshot-thumbnail-initial")).to_have_text("M")
        overlay = broken.locator(':scope > span[aria-hidden="true"]')
        assert overlay.evaluate("node => getComputedStyle(node).backgroundColor") == "rgba(0, 0, 0, 0)"
        expect(broken.frame_locator("iframe").locator("body")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
        working.scroll_into_view_if_needed()
        icon = working.frame_locator("iframe").locator(".favicon-thumbnail img")
        expect(icon).to_be_visible()
        expect(icon).to_have_js_property("naturalWidth", 28)
        responses.scroll_into_view_if_needed()
        card = responses.frame_locator("iframe")
        expect(card.get_by_text("Captured responses", exact=True)).to_be_visible()
        expect(card.locator("body")).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
        page.screenshot(path=str(tmp_path / f"{view}-favicon-fallback.png"))
        assert not errors
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_admin_previews_load_without_scrolling_and_after_panel_navigation(snapshot, admin_user, live_server, browser_runtime):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Folder, Snapshot
    from archivebox.machine.models import Machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**machine.config, "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    Folder.objects.create(name="Reading")
    for index in range(50):
        row = Snapshot.objects.create(url=f"https://example.com/preview/{index}", crawl=snapshot.crawl)
        from archivebox.core.models import ArchiveResult

        output = Path(row.output_dir) / "screenshot/screenshot.png"
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", output)
        files = {"screenshot.png": {"size": output.stat().st_size, "mimetype": "image/png"}}
        if index == 49:
            files["missing.png"] = files["screenshot.png"]
        ArchiveResult.objects.create(
            snapshot=row,
            plugin="screenshot",
            status="succeeded",
            output_str="screenshot/missing.png" if index == 49 else "screenshot/screenshot.png",
            output_files=files,
            output_size=output.stat().st_size,
        )
    origin = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        requests = []
        page.on(
            "request",
            lambda request: (
                requests.append(request.url) if "/preview/screenshot/" in urlsplit(request.url).path or "/_card/" in request.url else None
            ),
        )
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url(f"{origin}/admin/")
        requests.clear()
        # A normal sidebar click leaves the old document alive until the
        # response starts. Throttle both requests so a preview slot frees up
        # while navigation is pending. The destination itself has no rows.
        navigating = browser.new_page(storage_state=page.context.storage_state())
        previews = []
        navigating.on("request", lambda request: previews.append(request.url) if "/preview/screenshot/" in request.url else None)
        network = navigating.context.new_cdp_session(navigating)
        network.send("Network.enable")
        network.send(
            "Network.emulateNetworkConditionsByRule",
            {
                "offline": False,
                "matchedNetworkConditions": [
                    {
                        "urlPattern": f"{origin}/admin/core/snapshot/?folder=*",
                        "latency": 700,
                        "downloadThroughput": -1,
                        "uploadThroughput": -1,
                    },
                    {
                        "urlPattern": f"{origin}/admin/core/snapshot/*/preview/screenshot/*",
                        "latency": 200,
                        "downloadThroughput": -1,
                        "uploadThroughput": -1,
                    },
                ],
            },
        )
        # A slow unrelated image can delay window.load until every preview
        # has finished. Navigate as soon as the list starts fetching previews.
        with navigating.expect_request("**/preview/screenshot/**"):
            navigating.goto(f"{origin}/admin/core/snapshot/", wait_until="domcontentloaded")
        link = navigating.locator("#folder-sidebar").get_by_role("link", name="Reading", exact=True)
        target = link.evaluate("node => node.href")
        assert 0 < len(previews) < 50
        with navigating.expect_request(target):
            link.click(no_wait_after=True)
        started = len(previews)
        assert started < 50
        navigating.wait_for_url(target)
        expect(navigating.locator(".library-empty")).to_be_visible()
        assert len(previews) == started
        # Returning to the list must resume the remaining previews.
        navigating.go_back()
        expect(navigating.locator(".snapshot-thumbnail img:not([hidden])")).to_have_count(50)
        navigating.close()

        page.goto(f"{origin}/admin/core/snapshot/", wait_until="load")
        images = page.locator(".snapshot-thumbnail img:not([hidden])")
        expect(images).to_have_count(50)
        expect(page.locator(".snapshot-thumbnail iframe")).to_have_count(0)
        last_thumbnail = page.locator(".snapshot-thumbnail").last
        assert last_thumbnail.evaluate("node => node.getBoundingClientRect().top > innerHeight")
        assert page.evaluate("scrollY") == 0
        assert images.last.evaluate("image => image.naturalWidth") > 0
        assert images.first.evaluate("image => image.naturalWidth") > 0
        expect(images.first).to_have_attribute("src", re.compile(r"/screenshot/screenshot\.png\?"))
        assert all("thumbnail=1" in url for url in requests)
        assert images.last.evaluate("image => image.naturalWidth") == 400
        assert len(requests) == 51
        assert any("/screenshot/missing.png?" in url for url in requests)
        assert all("/_card/" not in url for url in requests)
        expect(last_thumbnail.locator(".snapshot-thumbnail-initial")).to_be_hidden()
        expect(page.locator(".snapshot-thumbnail:has(img) .snapshot-thumbnail-initial")).to_have_count(0)
        assert page.evaluate("""() => {
            const paint = performance.getEntriesByName('first-contentful-paint')[0].startTime;
            const images = performance.getEntriesByType('resource').filter(entry => entry.name.includes('/preview/screenshot/'));
            return images.length > 0 && images.every(image => image.startTime >= paint);
        }""")
        page.goto(f"{origin}/admin/core/snapshot/?view=grid", wait_until="load")
        expect(images.first).to_be_visible()
        # Replace the panel via the real search stream, without reloading.
        old_row = page.locator(".snapshot-thumbnail").first.element_handle()
        page.locator('#changelist-search [role="combobox"]').fill("meta:preview")
        page.locator('#changelist-search [role="combobox"]').press("Enter")
        page.wait_for_function("row => !row.isConnected", arg=old_row)
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        expect(images).to_have_count(50)
        # Without JS, the original visible letter/icon and native anchor remain.
        nojs = browser.new_context(java_script_enabled=False, storage_state=page.context.storage_state())
        fallback = nojs.new_page()
        fallback.goto(f"{origin}/admin/core/snapshot/", wait_until="load")
        expect(fallback.locator(".snapshot-thumbnail img")).to_have_count(0)
        expect(fallback.locator(".snapshot-thumbnail template[data-admin-preview]")).to_have_count(50)
        expect(fallback.locator(".snapshot-thumbnail iframe")).to_have_count(0)
        thumbnail = fallback.locator(".snapshot-thumbnail").first
        assert thumbnail.is_visible()
        assert thumbnail.locator(".snapshot-thumbnail-initial").is_visible()
        link = thumbnail.locator("xpath=..").get_attribute("href")
        assert link
        with fallback.expect_navigation() as navigation:
            thumbnail.click()
        from urllib.parse import urljoin

        assert fallback.url == urljoin(origin, link)
        assert navigation.value.status == 200
        print("NOJS", {"letter_visible": True, "native_link_opened": True, "inert_templates": 50})
        nojs.close()
        browser.close()


def test_pdf_grid_thumbnail_with_multiline_title(admin_client, snapshot):
    from archivebox.core.list_results_util import snapshot_related_files
    from archivebox.core.models import ArchiveResult

    name = "papersdl/Ring-opening metathesis polymerization of\n  N\n  -methylpyridinium.pdf.png"
    path = snapshot.output_dir / "pdftoppm" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", path)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="pdftoppm",
        status="succeeded",
        output_files={name: {"size": path.stat().st_size, "mimetype": "image/png"}},
    )
    url = snapshot_related_files([snapshot], ["pdftoppm"], {})[snapshot.pk]["pdftoppm/" + name]
    assert "%0A" in url
    response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/jpeg"


@pytest.mark.parametrize(("asset", "dimensions"), [("social-card.png", (400, 210)), ("share-iphone.png", (400, 400))])
def test_admin_thumbnail_preserves_original_and_requires_login(admin_client, snapshot, asset, dimensions):
    import json
    import subprocess
    import sys
    from io import BytesIO
    from django.conf import settings
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext
    from django.urls import reverse
    from PIL import Image
    from archivebox.core.models import ArchiveResult

    path = snapshot.output_dir / "screenshot/capture.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).parents[2] / "publicsite/assets" / asset, path)
    original = path.read_bytes()
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_str="screenshot/capture.png",
        output_files={"capture.png": {"size": len(original), "mimetype": "image/png"}},
    )
    url = reverse("admin:core_snapshot_preview", args=(snapshot.pk, "screenshot", path.name))
    small = url + "?thumbnail=1"
    response = admin_client.get(small, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/jpeg"
    assert "private" in response["Cache-Control"] and "immutable" in response["Cache-Control"]
    assert {"Cookie", "Authorization"} <= {s.strip() for s in response["Vary"].split(",")}
    assert len(response.content) < len(original) // 2
    with Image.open(BytesIO(response.content)) as image:
        assert image.size == dimensions
        image.verify()
    # A second HTTP worker must see exactly the same encoded JPEG without
    # repeating the PNG decode. Use a fresh interpreter with its own caches.
    info = path.stat()
    key = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    code = """
import json, sys
from django.conf import settings
from django.core.cache import caches
settings.configure(CACHES={'thumbnails': json.loads(sys.argv[1])})
sys.stdout.buffer.write(caches['thumbnails'].get(sys.argv[2]) or b'')
"""
    config = json.dumps(settings.CACHES["thumbnails"], default=str)
    assert subprocess.check_output([sys.executable, "-c", code, config, key]) == response.content
    with CaptureQueriesContext(connection) as queries:
        assert admin_client.get(small, HTTP_HOST=ADMIN_TEST_HOST).content == response.content
    # A grid can request fifty previews. Resolving the owner for each path
    # must not load the crawl's seed list or trigger separate relation reads.
    reads = [q["sql"] for q in queries if 'FROM "core_snapshot"' in q["sql"] or 'FROM "crawls_crawl"' in q["sql"]]
    assert len(reads) == 1
    assert '"auth_user"."username"' in reads[0]
    assert '"crawls_crawl"."urls"' not in reads[0]
    assert '"core_snapshot"."config"' not in reads[0]
    assert Client().get(small, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    full = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b"".join(full.streaming_content) == original == path.read_bytes()

    # A replaced or truncated capture must not reuse a previous thumbnail.
    path.write_bytes(original[:100])
    fallback = admin_client.get(small, HTTP_HOST=ADMIN_TEST_HOST)
    assert fallback["Content-Type"] == "image/png"
    assert b"".join(fallback.streaming_content) == original[:100]
