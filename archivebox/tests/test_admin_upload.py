# ci-runner: hosted
# ci-workers: 1
# The upload round trips each run a server, worker and browser. Competing
# collections on the shared disk can stall navigation between imports.
from archivebox.tests.conftest import set_machine_config
from typing import Any
import pytest

from archivebox.crawls.models import Crawl
from archivebox.tests.test_cli_add_1 import write_import_format_files


@pytest.mark.django_db(transaction=True)
def test_archivebox_exports_roundtrip_through_add(initialized_archive, browser_runtime, tmp_path, admin_user, httpserver):
    from datetime import datetime, timezone
    from playwright.sync_api import expect, sync_playwright

    from archivebox.exports.queryset import write_snapshot_metadata
    from archivebox.core.models import Snapshot, Tag
    from archivebox.tests.conftest import (
        cli_env,
        create_admin_and_token,
        get_free_port,
        run_queued_crawls,
        start_archivebox_server,
        stop_server,
    )
    from archivebox.tests.test_orm_helpers import use_archivebox_db
    from archivebox.tests.test_ui_add_view_runtime import _stop_worker

    originals: list[dict[str, Any]] = []
    source_crawl = Crawl.objects.create(created_by=admin_user, urls="https://example.com/")
    for index, path in enumerate(("/Research/", "/a,b", "/quoted")):
        httpserver.expect_request(path).respond_with_data("Imported page", content_type="text/plain")
        snapshot = Snapshot.objects.create(
            crawl=source_crawl,
            url=httpserver.url_for(path).replace("localhost", "127.0.0.1"),
            title=f'Research {index}, "quoted"\nsecond line',
            bookmarked_at=datetime(2020, 1, index + 1, 12, 34, 56, 123456, tzinfo=timezone.utc),
        )
        names = [f"topic-{index}", "reading list", 'quotes "preserved"']
        snapshot.tags.set([Tag.objects.get_or_create(name=name)[0] for name in names])
        originals.append({"url": snapshot.url, "title": snapshot.title, "bookmarked_at": snapshot.bookmarked_at, "tags": set(names)})
    files = []
    for format in ("csv", "jsonl"):
        source = tmp_path / f"snapshots.{format}"
        with source.open("w", newline="") as output:
            write_snapshot_metadata(Snapshot.objects.filter(crawl=source_crawl), format, output)
        files.append(source)
    port = get_free_port()
    env = cli_env(server=True, port=port, PLUGINS="parse_jsonl_urls,parse_txt_urls", ONLY_NEW="False", URL_DENYLIST="")
    create_admin_and_token(initialized_archive)
    try:
        start_archivebox_server(initialized_archive, port=port, env=env)
        _stop_worker(initialized_archive, "worker_runner")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            try:
                page = browser.new_page()
                base = f"http://admin.archivebox.localhost:{port}"
                page.goto(f"{base}/admin/login/?next=/add/")
                page.locator('[name="username"]').fill("apitestadmin")
                page.locator('[name="password"]').fill("testpass123")
                page.get_by_role("button", name="Log in", exact=True).click()
                add_url = base + "/add/"
                page.wait_for_url(add_url)
                for index, source in enumerate(files):
                    if index:
                        page.goto(add_url)
                    with page.expect_file_chooser() as chooser:
                        page.get_by_role("button", name="Upload", exact=True).click()
                    chooser.value.set_files(source)
                    expect(page.locator(".detected-url-value")).to_have_text([item["url"] for item in originals])
                    page.locator("#crawl-limits > summary").click()
                    page.locator("#id_url_filters_only_new").uncheck()
                    page.locator("#submit").click()
                    page.wait_for_url("**/admin/crawls/crawl/*/change/")
            finally:
                browser.close()
    finally:
        stop_server(initialized_archive)
    run_queued_crawls(initialized_archive, env=env)
    with use_archivebox_db(initialized_archive):
        assert Crawl.objects.count() == len(files)
        for crawl in Crawl.objects.all():
            assert crawl.snapshot_set.count() == len(originals)
            for original in originals:
                snapshot = crawl.snapshot_set.get(url=original["url"])
                assert snapshot.title == original["title"]
                assert snapshot.bookmarked_at == original["bookmarked_at"]
                assert set(snapshot.tags.values_list("name", flat=True)) == original["tags"]


@pytest.mark.django_db(transaction=True)
def test_large_csv_upload_preserves_full_input(live_server, admin_user, browser_runtime, settings, tmp_path):
    from hashlib import sha256
    from urllib.parse import urlsplit

    from playwright.sync_api import expect, sync_playwright

    from archivebox.exports.queryset import write_snapshot_metadata
    from archivebox.core.models import Snapshot

    base = f"http://archivebox.localhost:{urlsplit(live_server.url).port}"
    settings.CONFIG = settings.CONFIG.model_copy(update={"BASE_URL": base})
    set_machine_config(BASE_URL=base)
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://example.com/")
    Snapshot.objects.bulk_create(
        [
            Snapshot(crawl=crawl, url=f"https://example.com/{i:05}", title="CSV export " + "x" * 400, timestamp=str(1900600000 + i))
            for i in range(24000)
        ],
    )
    source = tmp_path / "snapshots.csv"
    with source.open("w") as output:
        write_snapshot_metadata(Snapshot.objects.filter(crawl=crawl), "csv", output)
    assert source.stat().st_size >= 12_000_000
    text = source.read_text()
    expected_bytes = text.encode()
    expected_preview = [len(expected_bytes), sha256(expected_bytes).hexdigest()]
    del expected_bytes
    admin_url = base.replace("//archivebox", "//admin.archivebox")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        try:
            page = browser.new_page()
            # Measure the UI in Chromium: the driver also serializes the large
            # preview request, which can delay Python after the UI is ready.
            page.add_init_script("""(() => {
                if (location.pathname !== '/add/') return;
                const start = Number(sessionStorage.getItem('test-csv-drop-start'));
                if (!start) return;
                const observer = new MutationObserver(() => {
                    if (document.querySelector('#url-upload-status')?.textContent !== 'File text added.'
                        || document.querySelectorAll('.detected-url-item').length !== 100
                        || document.querySelector('#detected-urls-summary')?.textContent !== '>100 total') return;
                    window.csvPreviewElapsedMs = performance.timeOrigin + performance.now() - start;
                    observer.disconnect();
                });
                observer.observe(document, {subtree: true, childList: true, characterData: true});
            })()""")
            page.goto(f"{admin_url}/admin/login/?next=/admin/crawls/crawl/")
            page.locator('[name="username"]').fill(admin_user.username)
            page.locator('[name="password"]').fill("testpassword")
            page.get_by_role("button", name="Log in", exact=True).click()
            expect(page.get_by_role("button", name="Upload file", exact=True)).to_have_count(0)
            page.wait_for_url("**/admin/crawls/crawl/")
            target = page.locator("#content")
            target.evaluate("""node => {
                const input = document.createElement('input');
                input.type = 'file';
                input.id = 'native-drop-source';
                input.hidden = true;
                node.append(input);
            }""")
            # Keep the browser's disk-backed File; locator.drop base64-decodes a copy before dispatch.
            target.locator("#native-drop-source").set_input_files(source)
            target.evaluate("""node => {
                const input = node.querySelector('#native-drop-source');
                sessionStorage.setItem('test-csv-drop-start', performance.timeOrigin + performance.now());
                const dataTransfer = new DataTransfer();
                dataTransfer.items.add(input.files[0]);
                for (const type of ['dragenter', 'dragover', 'drop'])
                    node.dispatchEvent(new DragEvent(type, { dataTransfer, bubbles: true, cancelable: true, composed: true }));
                input.remove();
            }""")
            page.wait_for_url("**/add/")
            expect(page.locator("#url-upload-status")).to_have_text("File text added.")
            expect(page.locator(".detected-url-item")).to_have_count(100)
            expect(page.locator("#detected-urls-summary")).to_have_text(">100 total")
            elapsed_ms = page.evaluate("window.csvPreviewElapsedMs")
            assert elapsed_ms is not None
            elapsed = elapsed_ms / 1000
            print(f"CSV upload: {source.stat().st_size:,} bytes, {elapsed:.2f}s to preview")
            assert elapsed < 5, f"Large CSV preview took {elapsed:.2f}s"
            # Verify the entire preview without sending the CSV back across the browser driver.
            preview = page.locator("#id_url").evaluate("""async input => {
                const bytes = new TextEncoder().encode(input.value);
                const digest = await crypto.subtle.digest("SHA-256", bytes);
                return [bytes.length, Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("")];
            }""")
            assert preview == expected_preview
            assert page.locator(".detected-url-item").count() <= 100
            with page.expect_response(
                lambda response: (
                    response.request.is_navigation_request() and response.request.method == "GET" and "/change/" in response.url
                ),
            ) as crawl_page:
                page.locator("#submit").click()
            page.wait_for_url("**/admin/crawls/crawl/*/change/")
            assert len(crawl_page.value.body()) < source.stat().st_size
            expect(page.get_by_role("link", name="Edit URLs", exact=True)).to_be_visible()
            expect(page.locator("#id_urls")).to_have_count(0)
        finally:
            browser.close()
    imported = Crawl.objects.exclude(pk=crawl.pk).get()
    assert imported.urls.replace("\r\n", "\n") == text
    assert "https://example.com/23999" in imported.urls


@pytest.mark.django_db(transaction=True)
def test_upload_browser_and_native_parser(initialized_archive, browser_runtime, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.tests.conftest import (
        cli_env,
        create_admin_and_token,
        get_free_port,
        run_archivebox_cmd,
        run_queued_crawls,
        start_archivebox_server,
        stop_server,
    )
    from archivebox.tests.test_cli_add_1 import IMPORT_FORMAT_ENV, IMPORT_FORMAT_EXPECTATIONS, assert_expected_import_snapshots
    from archivebox.tests.test_document_url_crawl import workbook_with_links
    from archivebox.tests.test_orm_helpers import use_archivebox_db
    from archivebox.tests.test_ui_add_view_runtime import _stop_worker

    files = write_import_format_files(tmp_path)
    port = get_free_port()
    env = cli_env(server=True, port=port, overrides=IMPORT_FORMAT_ENV)
    # Parsing precedes crawl setup, so an empty collection needs its import tools explicitly installed.
    run_archivebox_cmd(["install", *env["PLUGINS"].split(",")], cwd=initialized_archive, env=env, check=True, timeout=180)
    create_admin_and_token(initialized_archive)
    try:
        start_archivebox_server(initialized_archive, port=port, env=env)
        _stop_worker(initialized_archive, "worker_runner")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
            )
            try:
                page = browser.new_page()
                base = f"http://admin.archivebox.localhost:{port}"
                page.goto(f"{base}/admin/login/?next=/admin/crawls/crawl/")
                page.locator('[name="username"]').fill("apitestadmin")
                page.locator('[name="password"]').fill("testpass123")
                page.get_by_role("button", name="Log in", exact=True).click()
                for index, source in enumerate(files.values()):
                    list_path = "/admin/core/snapshot/" if index % 2 else "/admin/crawls/crawl/"
                    page.goto(base + list_path)
                    expect(page.locator("#crawl-drop-overlay")).to_be_hidden()
                    expect(page.get_by_role("button", name="Upload file", exact=True)).to_have_count(0)
                    page.locator("#content").drop({"files": source})
                    page.wait_for_url("**/add/")
                    expect(page.locator("#id_url")).to_have_value(source.read_text())
                    expect(page.locator("#url-counter")).not_to_have_text("0 URLs detected")
                    page.locator("#submit").click()
                    page.wait_for_url("**/admin/crawls/crawl/*/change/")
                    expect(page.locator("#id_urls")).to_have_value(source.read_text())
                # The menu picker and file drops both hand files to the Add form.
                page.goto(base + "/admin/core/snapshot/")
                page.locator(".library-import-toggle:visible").first.press("ArrowDown")
                with page.expect_file_chooser() as chooser:
                    page.get_by_role("menuitem", name="Upload file (or drag)", exact=True).press("Enter")
                workbook = tmp_path / "links.xlsx"
                workbook_urls = ("https://example.com/workbook-visible", "https://example.com/workbook-labeled")
                workbook.write_bytes(workbook_with_links(*workbook_urls))
                preview_posts = []

                def preview_kind(request):
                    if request.method != "POST" or request.url != f"{base}/add/":
                        return None
                    body = request.post_data_buffer or b""
                    # Chromium omits multipart file contents from the request event.
                    if b'name="url"' not in body:
                        return "workbook"
                    if all(url.encode() in body for url in workbook_urls):
                        return "complete URL preview"
                    return "partial URL preview"

                def record_preview_request(request):
                    if kind := preview_kind(request):
                        preview_posts.append(kind)

                page.on("request", record_preview_request)
                with (
                    page.expect_response(lambda response: preview_kind(response.request) == "workbook", timeout=5000) as workbook_preview,
                    page.expect_response(
                        lambda response: preview_kind(response.request) == "complete URL preview",
                        timeout=5000,
                    ) as preview,
                ):
                    chooser.value.set_files([files["rss"], files["netscape"], workbook])
                page.wait_for_url("**/add/")
                expect(page.locator("#id_url")).to_have_value(
                    "\n".join((files["rss"].read_text() + files["netscape"].read_text().rstrip("\n"), *workbook_urls)),
                )
                expect(page.locator("#url-upload-status")).to_have_text("File text added.")
                assert workbook_preview.value.ok
                assert workbook_preview.value.json()["urls"] == list(workbook_urls)
                assert preview.value.ok
                page.remove_listener("request", record_preview_request)
                assert preview_posts == ["workbook", "complete URL preview"]
                page.reload()
                expect(page.locator("#id_url")).to_have_value("")
                page.go_back()
                expect(page.locator("#crawl-drop-overlay")).to_be_hidden()
                page.get_by_role("link", name="Add", exact=True).click()
                with page.expect_file_chooser() as chooser:
                    page.get_by_role("button", name="Upload", exact=True).click()
                chooser.value.set_files(files["txt"])
                page.wait_for_url("**/add/")
                expect(page.locator("#id_url")).to_have_value(files["txt"].read_text())
                # Drag actual selected text with native mouse events, without
                # dispatching synthetic drop events or replacing a handler.
                response = page.goto(base + "/admin/crawls/crawl/add/")
                assert response is not None and response.status == 200 and response.url == base + "/admin/crawls/crawl/add/", response
                text = page.locator("#id_urls")
                text.fill("https://example.com/dropped-text")
                text.select_text()
                box = text.bounding_box()
                assert box is not None
                page.mouse.move(box["x"] + 35, box["y"] + 22)
                page.mouse.down()
                # Native text dragging requires a held press; moving at once
                # starts a new text selection on macOS.
                page.wait_for_timeout(200)
                page.mouse.move(box["x"] + 80, box["y"] + 22, steps=10)
                page.mouse.move(500, 90, steps=20)
                page.screenshot(path=str(tmp_path / "drop-overlay.png"))
                expect(page.locator("#crawl-drop-overlay")).to_be_visible()
                expect(page.locator("#crawl-drop-title")).to_have_text("Drop to create a crawl")
                page.mouse.up()
                page.wait_for_url("**/add/")
                expect(page.locator("#id_url")).to_have_value("https://example.com/dropped-text")
                page.locator("#submit").click()
                page.wait_for_url("**/admin/crawls/crawl/*/change/")
                expect(page.locator("#id_urls")).to_have_value("https://example.com/dropped-text")
            finally:
                browser.close()
    finally:
        stop_server(initialized_archive)

    run_queued_crawls(initialized_archive, env=env, timeout=240)
    assert_expected_import_snapshots(initialized_archive, {case["url"] for case in IMPORT_FORMAT_EXPECTATIONS.values()})
    with use_archivebox_db(initialized_archive):
        assert Crawl.objects.count() == 7
        for name, case in IMPORT_FORMAT_EXPECTATIONS.items():
            # Native HTML form submission normalizes textarea newlines to CRLF.
            crawl = Crawl.objects.get(urls=files[name].read_text().replace("\n", "\r\n"))
            snapshot = crawl.snapshot_set.get(url=case["url"])
            assert snapshot.depth == 0
            if "title" in case:
                assert "date" in case and "tags" in case
                assert snapshot.title == case["title"]
                assert snapshot.bookmarked_at.date().isoformat() == case["date"]
                assert case["tags"].issubset(set(snapshot.tags.values_list("name", flat=True)))
        assert Crawl.objects.get(urls="https://example.com/dropped-text").snapshot_set.get().url == "https://example.com/dropped-text"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        (
            "bookmarks.csv",
            b'\xef\xbb\xbftype,schema_version,url,title\r\nSnapshot,1,https://www.rfc-editor.org/rfc/rfc9110.html,"quotes ""and""\ra newline \xff"\r',
        ),
        ("bookmarks.jsonl", b'\xef\xbb\xbf{"url":"https://www.rfc-editor.org/rfc/rfc9110.html","title":"UTF-8 \xff"}\r'),
    ],
)
def test_upload_file_preview_matches_existing_text(admin_user, settings, tmp_path, filename, contents):
    from django.test import Client

    from archivebox.tests.conftest import ADMIN_TEST_HOST

    client = Client(enforce_csrf_checks=True, HTTP_HOST=ADMIN_TEST_HOST)
    client.force_login(admin_user)
    assert client.get("/add/").status_code == 200
    csrf = client.cookies[settings.CSRF_COOKIE_NAME].value
    source = tmp_path / filename
    source.write_bytes(contents)
    text = contents.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    fields = {"preview": "1", "csrfmiddlewaretoken": csrf}
    expected = client.post("/add/", {**fields, "url": text})
    with source.open("rb") as stream:
        actual = client.post("/add/", {**fields, "url": stream})
    assert actual.status_code == expected.status_code == 200
    assert (
        actual.json()
        == expected.json()
        == {
            "format": "csv" if filename.endswith(".csv") else "json",
            "urls": ["https://www.rfc-editor.org/rfc/rfc9110.html"],
        }
    )
    with source.open("rb") as stream:
        assert client.post("/add/", {"preview": "1", "url": stream}).status_code == 403
    with source.open("rb") as stream:
        assert client.post("/add/", {**fields, "url": ["", stream]}).json() == {"format": None, "urls": []}
    with source.open("rb") as stream, source.open("rb") as other:
        assert client.post("/add/", {**fields, "url": [stream, other]}).status_code == 400

    # Both versions of the same body must cross Django's configured threshold together.
    post_cost = sum(len(key) + 2 + len(value.encode()) for key, value in {**fields, "url": text}.items())
    for budget, status in ((post_cost, 200), (post_cost - 1, 400)):
        settings.DATA_UPLOAD_MAX_MEMORY_SIZE = budget
        assert client.post("/add/", {**fields, "url": text}).status_code == status
        with source.open("rb") as stream:
            assert client.post("/add/", {**fields, "url": stream}).status_code == status

    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 256
    for contents in (b"\xff" * 100, b"x" * 512):
        source.write_bytes(contents)
        with source.open("rb") as stream:
            assert client.post("/add/", {**fields, "url": stream}).status_code == 400
    assert not Crawl.objects.exists()


@pytest.mark.django_db
def test_large_crawl_urls_open_only_in_native_editor(admin_user, django_user_model):
    import json

    from django.contrib.auth.models import Permission
    from django.test import Client
    from lxml.html import fromstring

    from archivebox.core.models import Folder
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    raw = "https://archivebox.io/\r\n" + "# local editor fixture\r\n" * 2300
    folder = Folder.objects.create(name="Crawl uploads", created_by=admin_user, permissions="private")
    crawl = Crawl.objects.create(created_by=admin_user, urls=raw, folder=folder)
    path = crawl.admin_change_url
    owner = Client(enforce_csrf_checks=True)
    owner.force_login(admin_user)
    for suffix in ("", "?edit_urls=0", "?edit_urls=1&edit_urls=1"):
        response = owner.get(path + suffix, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert b'id="id_urls"' not in response.content
        assert b"Edit URLs" in response.content
    editor = owner.get(path + "?edit_urls=1", HTTP_HOST=ADMIN_TEST_HOST)
    assert editor.status_code == 200
    assert editor.context["adminform"].form.initial["urls"] == raw
    assert b'id="id_urls"' in editor.content

    def form_data(**changes):
        return {
            "status": crawl.status,
            "max_depth": crawl.max_depth,
            "label": "Updated metadata",
            "folder": str(folder.pk),
            "config": json.dumps({}),
            "url_filters_allowlist": "",
            "url_filters_denylist": "",
            "_continue": "Save",
            **changes,
        }

    assert owner.post(path + "?edit_urls=1", form_data(urls="https://archivebox.io/other"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    csrf = fromstring(editor.content).xpath('//input[@name="csrfmiddlewaretoken"]/@value')[0]
    saved = owner.post(path, form_data(csrfmiddlewaretoken=csrf, urls="ignored on metadata save"), HTTP_HOST=ADMIN_TEST_HOST)
    assert saved.status_code == 302
    crawl.refresh_from_db()
    assert crawl.label == "Updated metadata"
    assert crawl.urls == raw

    viewer = django_user_model.objects.create_user(username="local-viewer", is_staff=True)
    reader = Client()
    reader.force_login(viewer)
    assert reader.get(path + "?edit_urls=1", HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    viewer.user_permissions.add(*Permission.objects.filter(codename__in=("view_crawl", "view_snapshot")))
    # The model permission alone cannot open another user's crawl.
    denied = reader.get(path + "?edit_urls=1", HTTP_HOST=ADMIN_TEST_HOST)
    assert denied.status_code == 302 and denied["Location"] == "/admin/"
    folder.shared_with.add(viewer)
    response = reader.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200 and b"View URLs" in response.content and b"Edit URLs" not in response.content
    assert reader.post(path + "?edit_urls=1", form_data(urls="https://archivebox.io/other"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 403

    edited = owner.post(
        path + "?edit_urls=1",
        form_data(csrfmiddlewaretoken=csrf, urls="https://archivebox.io/other"),
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert edited.status_code == 302
    crawl.refresh_from_db()
    assert crawl.urls == "https://archivebox.io/other"
    assert b'id="id_urls"' in owner.get(path, HTTP_HOST=ADMIN_TEST_HOST).content
