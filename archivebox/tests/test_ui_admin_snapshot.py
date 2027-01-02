"""Snapshot model and admin UI tests."""

from archivebox.tests import require
import csv
import json
import os
import re
import shutil
import warnings
import zipfile
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.paginator import UnorderedObjectListWarning
from django.template import Context
from django.test import Client, RequestFactory
from django.urls import reverse

from archivebox.core.middleware import ADMIN_LOGIN_HINT_COOKIE
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_persona_cookies, set_machine_config
from archivebox.tests.test_archive_result_service import _run_shipped_snapshot_hook

pytestmark = pytest.mark.django_db(transaction=True)
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("evicted", [False, True])
def test_bulk_snapshot_delete_keeps_rows_until_worker_verifies_files(client, admin_user, crawl, evicted):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.workers.runner import run_pending_crawls

    snapshots = [Snapshot.objects.create(url=f"https://example.com/delete/{i}", crawl=crawl) for i in range(2)]
    output_dirs = [snapshot.output_dir for snapshot in snapshots]
    for snapshot, output_dir in zip(snapshots, output_dirs):
        (output_dir / "wget").mkdir(parents=True, exist_ok=True)
        (output_dir / "wget" / "index.html").write_text("real saved output")
        ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", hook_name="on_Snapshot__06_wget", status="succeeded")
    ids = [snapshot.pk for snapshot in snapshots]
    client.force_login(admin_user)
    response = client.post(
        reverse("admin:core_snapshot_changelist"),
        {"action": "delete_snapshots", ACTION_CHECKBOX_NAME: [str(pk) for pk in ids]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert Snapshot.objects.filter(pk__in=ids, status="deleting").count() == 2
    requested = {row.pk: row.modified_at.isoformat() for row in Snapshot.objects.filter(pk__in=ids)}
    assert ArchiveResult.objects.filter(snapshot_id__in=ids).count() == 2
    assert all((path / "wget" / "index.html").is_file() for path in output_dirs)
    assert all(not (path / "DELETED_AT.txt").exists() for path in output_dirs)
    pending = client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert pending.status_code == 200
    assert "Deleting" in pending.content.decode()
    if evicted:
        # A peer can sync the payload back later even if it is currently absent.
        shutil.rmtree(output_dirs[0])
    run_pending_crawls(maintenance_only=True)
    assert not Snapshot.objects.filter(pk__in=ids).exists()
    assert not ArchiveResult.objects.filter(snapshot_id__in=ids).exists()
    assert all(list(path.iterdir()) == [path / "DELETED_AT.txt"] for path in output_dirs)
    for pk, path in zip(ids, output_dirs):
        lines = (path / "DELETED_AT.txt").read_text().splitlines()
        assert lines[0] == requested[pk]
        assert lines[1] == f"user: id={admin_user.pk} username={admin_user.username}"
        assert lines[3] == f'method: api=admin cmd="POST {reverse("admin:core_snapshot_changelist")}"'


def test_snapshot_delete_preserves_rows_when_real_filesystem_cleanup_fails(snapshot):
    from archivebox.core.models import ArchiveResult, Snapshot

    output_dir = snapshot.output_dir
    protected = output_dir / "wget"
    protected.mkdir(parents=True, exist_ok=True)
    saved_file = protected / "index.html"
    saved_file.write_text("must not lose the row before this file is removed")
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", hook_name="on_Snapshot__06_wget", status="succeeded")
    snapshot_id = snapshot.pk
    protected.chmod(0o500)
    try:
        with pytest.raises(PermissionError):
            Snapshot.objects.filter(pk=snapshot_id).delete()
        assert Snapshot.objects.filter(pk=snapshot_id, status="deleting").exists()
        assert ArchiveResult.objects.filter(pk=result.pk).exists()
        assert saved_file.is_file()
        from archivebox.workers.runner import run_pending_crawls

        run_pending_crawls(maintenance_only=True)
        assert Snapshot.objects.filter(pk=snapshot_id, status="deleting").exists()
        assert saved_file.is_file()
    finally:
        protected.chmod(0o700)
    run_pending_crawls(maintenance_only=True)
    assert not Snapshot.objects.filter(pk=snapshot_id).exists()
    assert list(output_dir.iterdir()) == [output_dir / "DELETED_AT.txt"]


def test_failed_hook_partial_file_does_not_become_successful_card(snapshot, cached_abxpkg_lib_dir, recursive_test_site):
    # Gallery-DL writes metadata before this real local download returns404.
    # The partial artifact belongs to this failed attempt, not an older capture.
    snapshot.url = recursive_test_site["root_url"] + "wikipedia/commons/a/a9/Missing.jpg"
    snapshot.save(update_fields=["url"])
    partial = Path(snapshot.output_dir) / "gallerydl" / "info.json"
    partial.parent.mkdir(parents=True, exist_ok=True)
    previous = partial.parent / "previous.json"
    previous.write_text('{"title":"Previous capture"}\n')
    assert not partial.exists()
    process, result = _run_shipped_snapshot_hook(
        snapshot,
        plugin="gallerydl",
        hook_name="on_Snapshot__32_gallerydl.finite.bg.py",
        lib_dir=cached_abxpkg_lib_dir,
        expected_exit_codes=(1,),
    )
    assert "404" in process.stderr
    assert result is not None
    assert result.status == "failed"
    assert "info.json" in result.output_files
    assert "previous.json" not in result.output_files
    assert previous.read_text() == '{"title":"Previous capture"}\n'
    assert result.output_files["info.json"]["size"] == partial.stat().st_size > 0
    assert json.loads(partial.read_text())
    context = snapshot.get_html_details_context()
    assert not any(output["name"] == "gallerydl" for output in context["archiveresults"])
    assert any(item["name"].endswith("(failed)") for item in context["failed_items"])
    assert partial.is_file()


def test_current_snapshot_layout_has_no_top_level_timestamp_projection(snapshot):
    from archivebox.config import CONSTANTS

    legacy_path = CONSTANTS.ARCHIVE_DIR / snapshot.timestamp

    assert Path(snapshot.output_dir).is_relative_to(CONSTANTS.ARCHIVE_DIR / "users")
    assert not legacy_path.exists()
    assert not legacy_path.is_symlink()


def test_isolated_snapshot_delete_button_hands_off_to_admin_without_sharing_admin_cookies(
    snapshot,
    admin_user,
    real_hash_projection,
    live_server,
    browser_runtime,
):
    from playwright.sync_api import sync_playwright

    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host

    _process, result = real_hash_projection
    assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
    output_paths = [Path(snapshot.output_dir) / "hashes" / path for path in result.output_file_paths()]
    assert output_paths and all(path.is_file() for path in output_paths)
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", SERVER_SECURITY_MODE="safe-subdomains-fullreplay")
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])

    admin_origin = f"http://admin.archivebox.localhost:{port}"
    web_origin = f"http://web.archivebox.localhost:{port}"
    snap_origin = f"http://{get_snapshot_host(str(snapshot.id))}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1, MAP archivebox.localhost 127.0.0.1"],
        )
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{admin_origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url(f"{admin_origin}/admin/")

        admin_cookies = {require(cookie.get("name")) for cookie in context.cookies([admin_origin])}
        web_cookies = {require(cookie.get("name")) for cookie in context.cookies([web_origin])}
        snap_cookies = {require(cookie.get("name")) for cookie in context.cookies([snap_origin])}
        assert any(name.startswith("archivebox_sessionid_") for name in admin_cookies)
        assert ADMIN_LOGIN_HINT_COOKIE in web_cookies & snap_cookies
        assert not any(name.startswith("archivebox_sessionid_") or "csrf" in name.lower() for name in web_cookies | snap_cookies)

        viewer = f"{web_origin}/{snapshot.url_path}/index.html"
        response = require(page.goto(viewer))
        assert urlsplit(page.url).hostname == "web.archivebox.localhost"
        edit = page.get_by_role("link", name="Edit snapshot")
        assert edit.is_visible()
        assert "private" in response.headers["cache-control"]
        assert page.get_by_role("link", name="Download snapshot ZIP").is_visible()
        edit.click()
        page.wait_for_url(admin_origin + reverse("admin:core_snapshot_change", args=[snapshot.pk]))
        assert page.locator("#snapshot_form #id_title").is_editable()
        files = require(page.goto(f"{snap_origin}/?files=1"))
        assert "private" in files.headers["cache-control"]
        assert page.locator('a[href*="download=zip"]').count() >= 2
        page.goto(viewer)
        page.locator(".output-stack-metadata").click()
        delete_button = page.locator(f'.stack-tray [data-archive-result-ids="{result.id}"]')
        delete_button.click()
        page.wait_for_url(
            lambda url: (
                urlsplit(url).hostname == "admin.archivebox.localhost" and urlsplit(url).path.endswith("/admin/core/archiveresult/")
            ),
        )
        confirm_button = page.locator('input[type="submit"][value="Yes, I’m sure"]')
        assert confirm_button.is_visible()
        assert all(path.is_file() for path in output_paths)
        confirm_button.click()
        page.wait_for_load_state("domcontentloaded")
        browser.close()
    assert not ArchiveResult.objects.filter(pk=result.pk).exists()
    assert not any(path.exists() for path in output_paths)


@pytest.fixture
def real_hash_projection(snapshot, cached_abxpkg_lib_dir):
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    (snapshot.output_dir / "source.txt").write_text("real snapshot admin input", encoding="utf-8")
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="hashes",
        hook_name="on_Snapshot__93_hashes.py",
        lib_dir=cached_abxpkg_lib_dir,
    )


@pytest.fixture
def real_failed_title_projection(snapshot, cached_abxpkg_lib_dir):
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="title",
        hook_name="on_Snapshot__54_title.js",
        lib_dir=cached_abxpkg_lib_dir,
        expected_exit_codes=(1,),
    )


@pytest.fixture
def real_noresults_projection(snapshot, cached_abxpkg_lib_dir):
    staticfile_dir = snapshot.output_dir / "staticfile"
    staticfile_dir.mkdir(parents=True, exist_ok=True)
    (staticfile_dir / "input.txt").write_text("plain text without links", encoding="utf-8")
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="parse_txt_urls",
        hook_name="on_Snapshot__71_parse_txt_urls.py",
        lib_dir=cached_abxpkg_lib_dir,
    )


@pytest.fixture
def real_parse_projection(snapshot, cached_abxpkg_lib_dir):
    staticfile_dir = snapshot.output_dir / "staticfile"
    staticfile_dir.mkdir(parents=True, exist_ok=True)
    (staticfile_dir / "input.txt").write_text("https://example.org/parsed\n", encoding="utf-8")
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="parse_txt_urls",
        hook_name="on_Snapshot__71_parse_txt_urls.py",
        lib_dir=cached_abxpkg_lib_dir,
    )


@pytest.fixture
def running_wget_projection(snapshot, blocking_http_server, monkeypatch):
    from django.db import transaction
    from django.utils import timezone

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.services import archive_result_service
    from archivebox.workers.runner import run_due_snapshot

    now = timezone.now()
    Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.STARTED, retry_at=now, modified_at=now)
    Snapshot.objects.filter(pk=snapshot.pk).update(
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=now,
        downloaded_at=None,
        url=blocking_http_server.url,
        config={"PLUGINS": "wget"},
    )
    snapshot.refresh_from_db()
    errors = []
    result_started = Event()
    save_result = archive_result_service.mark_archiveresult_started

    def observe_result(event, *, snapshot_id, process_id):
        save_result(event, snapshot_id=snapshot_id, process_id=process_id)
        if str(snapshot_id) == str(snapshot.pk) and event.plugin_name == "wget":
            transaction.on_commit(result_started.set)

    monkeypatch.setattr(archive_result_service, "mark_archiveresult_started", observe_result)

    def run_snapshot():
        try:
            assert run_due_snapshot(snapshot, lock_seconds=60) is True
        except BaseException as err:
            errors.append(err)
        finally:
            blocking_http_server.request_started.set()

    runner = Thread(target=run_snapshot, name="archivebox-test-admin-wget-runner")
    runner.start()
    try:
        assert blocking_http_server.request_started.wait(timeout=20), "wget did not reach the local origin"
        assert errors == []
        # The child can reach HTTP before the asynchronous ProcessStarted
        # handler commits the running ArchiveResult.
        assert result_started.wait(timeout=10), "running wget result was not committed"
        result = ArchiveResult.objects.get(snapshot=snapshot, plugin="wget")
        assert result.status == ArchiveResult.StatusChoices.STARTED
        yield result
    finally:
        blocking_http_server.release_response.set()
        runner.join(timeout=30)
        assert not runner.is_alive(), "wget runner did not exit after releasing the origin"
        assert errors == []


@pytest.fixture
def real_skipped_hash_projection(snapshot, cached_abxpkg_lib_dir):
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="hashes",
        hook_name="on_Snapshot__93_hashes.py",
        lib_dir=cached_abxpkg_lib_dir,
        env={"HASHES_ENABLED": "False"},
    )


def test_snapshot_changelist_uses_stable_ordering_without_unordered_paginator_warning(admin_client, snapshot):
    url = reverse("admin:core_snapshot_changelist")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    assert not any(issubclass(warning.category, UnorderedObjectListWarning) for warning in caught)
    assert response.context["cl"].queryset.ordered is True
    assert response.context["cl"].queryset.query.order_by[0] == "-created_at"
    assert b"archivebox-search-stream-status" in response.content
    assert b"Searching matching snapshots..." in response.content


def test_snapshot_changelist_thumbnail_uses_prefetched_screenshot(admin_client, snapshot, real_hash_projection):
    from archivebox.core.models import ArchiveResult

    snapshot.title = "Preview destination test"
    snapshot.save(update_fields=["title"])
    _process, result = real_hash_projection
    ArchiveResult.objects.filter(pk=result.pk).update(
        plugin="screenshot",
        hook_name="on_Snapshot__40_screenshot.js",
        output_size=128,
        output_files={"screenshot.png": {"size": 128, "root_relative": True}},
    )

    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    html = response.content.decode()
    preview_cell = re.search(r'<td class="field-preview_icon">(.*?)</td>', html, re.S)
    title_cell = re.search(r'<td class="field-title_str">(.*?)</td>', html, re.S)
    assert preview_cell and title_cell
    assert "<template data-admin-preview>" in preview_cell.group(1)
    assert "screenshot.png?" in preview_cell.group(1)
    assert "<iframe" not in preview_cell.group(1)
    preview_link = re.search(r'<a href="([^"]+)"', preview_cell.group(1))
    title_link = re.search(r'<a href="([^"]+)"', title_cell.group(1))
    assert preview_link and title_link
    assert preview_link.group(1) == title_link.group(1)
    assert preview_link.group(1).endswith(f"/{snapshot.archive_path_from_db}")


def test_snapshot_grid_missing_preview_is_inside_snapshot_detail_link(admin_client, snapshot):
    snapshot.status = snapshot.StatusChoices.SEALED
    snapshot.title = None
    snapshot.save(update_fields=["status", "title"])

    response = admin_client.get(reverse("admin:grid"), HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    html = response.content.decode()
    thumbnail_link = re.search(
        r'<a href="([^"]+)" class="card-thumbnail">(.*?)</a>',
        html,
        re.S,
    )
    title_link = re.search(
        r'<div class="card-title"[^>]*>\s*<a href="([^"]+)">',
        html,
        re.S,
    )
    assert thumbnail_link and title_link
    assert thumbnail_link.group(1) == title_link.group(1)
    assert thumbnail_link.group(1).endswith(f"/{snapshot.archive_path_from_db}")
    assert 'aria-label="Preview of example.com"' in thumbnail_link.group(2)
    assert re.search(r'class="snapshot-thumbnail-initial"[^>]*>E</span>', thumbnail_link.group(2))
    assert "<iframe" not in thumbnail_link.group(2)
    assert "snapshot-thumbnail-caption" not in thumbnail_link.group(2)
    # Completed non-HTML captures can have no page title. They are not pending.
    assert '<span class="title-text">example.com</span>' in html
    assert "Pending..." not in html


@pytest.mark.parametrize("plugin", ["screenshot", "chrome_extension_screenshot", "chrome_extension_viewport"])
@pytest.mark.parametrize(
    "filename,fixture,mime",
    [("screenshot.jpg", "pic.jpg", "image/jpeg"), ("screenshot-1.png", "work-1.png", "image/png")],
)
def test_screenshot_fallbacks(admin_client, client, snapshot, plugin, filename, fixture, mime):
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host

    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    directory = snapshot.output_dir / plugin
    directory.mkdir(parents=True, exist_ok=True)
    images = Path(__file__).parent / "fixtures/bablosoft-lazy-image"
    shutil.copyfile(images / fixture, directory / filename)
    # A later page can be larger than the first and still isn't a cover.
    shutil.copyfile(REPO_ROOT / "publicsite/assets/social-card.png", directory / "screenshot-2.png")
    files = {p.name: {"size": p.stat().st_size} for p in directory.glob("screenshot*")}
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status="succeeded",
        output_str=f"{plugin}/screenshot.png",
        output_files=files,
    )
    assert result.embed_path() == f"{plugin}/{filename}"
    assert snapshot.plugin_output_path("screenshot") == result.embed_path()
    host = get_snapshot_host(str(snapshot.pk))
    old_path = f"/{plugin}/screenshot.png"
    admin_path = reverse("admin:core_snapshot_preview", args=(snapshot.pk, plugin, "screenshot.png"))
    for response in (client.get(old_path, HTTP_HOST=host), admin_client.get(admin_path, HTTP_HOST=ADMIN_TEST_HOST)):
        assert response.status_code == 200
        assert response["Content-Type"] == mime
        assert b"".join(response.streaming_content) == (images / fixture).read_bytes()
    for path in (f"/_card/{result.pk}", old_path + "?preview=1"):
        response = client.get(path, HTTP_HOST=host)
        assert response.status_code == 200
        assert f"/{plugin}/{filename}" in response.content.decode()


def test_screenshot_uploads_and_server_capture_have_separate_previews(client, api_headers, snapshot):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.plugins.discovery import get_snapshot_role_paths

    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    images = Path(__file__).parent / "fixtures/bablosoft-lazy-image"
    plugin = "chrome_extension_screenshot"
    png = (images / "work-1.png").read_bytes()
    # OPFS directory enumeration can upload a later tile before the top of the page.
    response = client.post(
        "/api/v1/core/archiveresults",
        {
            "snapshot_id": str(snapshot.id),
            "plugin": plugin,
            "files": [
                SimpleUploadedFile(name, png, content_type="image/png")
                for name in ("screenshot-2.png", "screenshot.png", "screenshot-1.png")
            ],
            "output_str": "screenshot-2.png",
        },
        **api_headers,
    )
    assert response.status_code == 200, response.content
    uploaded = ArchiveResult.objects.get(pk=response.json()["id"])
    path = snapshot.output_dir / "screenshot" / "screenshot.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(images / "pic.jpg", path)
    server = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_files={path.name: {"size": path.stat().st_size, "mimetype": "image/jpeg"}},
    )
    first_page = f"{plugin}/screenshot-1.png"
    assert uploaded.embed_path() == first_page
    for results in ([uploaded, server], [server, uploaded]):
        assert list(get_snapshot_role_paths(snapshot, results, "primary_preview")) == ["screenshot/screenshot.jpg", first_page]
    # Old links still open the stitched viewer. The corresponding raw
    # screenshot.png remains the original viewport for downloads.
    for filename in ("screenshot-1.png", "screenshot.png"):
        preview = client.get(f"/{plugin}/{filename}?preview=1", HTTP_HOST=get_snapshot_host(str(snapshot.pk)))
        assert preview.status_code == 200
        assert re.findall(r'<img src="[^"]*/(screenshot[^"]+)"', preview.content.decode()) == ["screenshot-1.png", "screenshot-2.png"]


def test_snapshot_card_metadata_only_serves_declared_json(admin_client, snapshot, real_hash_projection):
    _, result = real_hash_projection
    directory = Path(snapshot.output_dir) / "seo"
    directory.mkdir(parents=True, exist_ok=True)
    metadata = {"@context": "https://schema.org", "@type": "Article", "author": "Peter Zhu", "datePublished": "2026-12-19"}
    # The admin preview requires a registered metadata reader and a recorded output.
    # Identical file contents let us check each requirement independently.
    (directory / "Article.jsonld").write_text(json.dumps(metadata))
    (directory / "seo.json").write_text(json.dumps(metadata))
    (directory / "WebPage.jsonld").write_text(json.dumps(metadata))
    (directory / "other.json").write_text(json.dumps(metadata))
    result.plugin = "seo"
    result.status = "succeeded"
    recorded = ("Article.jsonld", "other.json")
    result.output_files = {name: {"size": (directory / name).stat().st_size} for name in recorded}
    result.save(update_fields=["plugin", "status", "output_files"])

    def url(name):
        return reverse("admin:core_snapshot_preview", args=(snapshot.pk, "seo", name), query={"metadata": 1})

    response = admin_client.get(url("Article.jsonld"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json() == metadata
    assert Client().get(url("Article.jsonld"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert response["X-Content-Type-Options"] == "nosniff"
    assert "private" in response["Cache-Control"]
    assert Client().get(url("seo.json"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    for name in ("other.json", "WebPage.jsonld"):
        assert admin_client.get(url(name), HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    assert admin_client.get(url("seo.json"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    # Once recorded, the article reader exposes only its selected fields, not the raw document.
    result.output_files["seo.json"] = {"size": (directory / "seo.json").stat().st_size}
    result.save(update_fields=["output_files"])
    article = admin_client.get(url("seo.json"), HTTP_HOST=ADMIN_TEST_HOST)
    assert article.status_code == 200
    assert article.json() == {"author": "Peter Zhu", "published": "2026-12-19"}
    (directory / "Article.jsonld").write_text("<html></html>")
    assert admin_client.get(url("Article.jsonld"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


def test_snapshot_grid_serves_extension_preview_from_authenticated_admin_origin(admin_client, snapshot, real_hash_projection):
    _process, result = real_hash_projection
    preview_dir = Path(snapshot.output_dir) / "chrome_extension_screenshot"
    preview_dir.mkdir(parents=True, exist_ok=True)
    preview_bytes = b"\x89PNG\r\n\x1a\nreal-extension-preview"
    (preview_dir / "screenshot.png").write_bytes(preview_bytes)
    result.plugin = "chrome_extension_screenshot"
    result.status = "succeeded"
    result.output_files = {"screenshot.png": {"size": len(preview_bytes), "mimetype": "image/png"}}
    result.save(update_fields=["plugin", "status", "output_files"])

    grid_response = admin_client.get(reverse("admin:grid"), HTTP_HOST=ADMIN_TEST_HOST)

    assert grid_response.status_code == 200
    html = grid_response.content.decode()
    preview_url = reverse(
        "admin:core_snapshot_preview",
        args=(snapshot.pk, "chrome_extension_screenshot", "screenshot.png"),
    )
    assert f'src="{preview_url}?' in html
    assert f"_card/{result.id}" not in html

    preview_response = admin_client.get(preview_url, HTTP_HOST=ADMIN_TEST_HOST)

    assert preview_response.status_code == 200
    assert b"".join(preview_response.streaming_content) == preview_bytes
    assert preview_response["Content-Type"] == "image/png"
    assert {part.strip() for part in preview_response["Cache-Control"].split(",")} == {
        "private",
        "max-age=604800",
        "immutable",
    }
    assert {part.strip() for part in preview_response["Vary"].split(",")} >= {"Cookie", "Authorization"}
    assert preview_response["X-Content-Type-Options"] == "nosniff"

    not_modified = admin_client.get(
        preview_url,
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_IF_MODIFIED_SINCE=preview_response["Last-Modified"],
    )
    assert not_modified.status_code == 304
    assert {part.strip() for part in not_modified["Cache-Control"].split(",")} == {
        "private",
        "max-age=60",
        "stale-while-revalidate=300",
    }
    assert {part.strip() for part in not_modified["Vary"].split(",")} >= {"Cookie", "Authorization"}

    denied = Client().get(preview_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert denied.status_code in (301, 302)
    assert {part.strip() for part in denied["Cache-Control"].split(",")} == {"private", "no-store"}

    disallowed_dir = Path(snapshot.output_dir) / "singlefile"
    disallowed_dir.mkdir(parents=True, exist_ok=True)
    (disallowed_dir / "singlefile.html").write_text("<script>document.cookie</script>", encoding="utf-8")
    result.plugin = "singlefile"
    result.output_files = {"singlefile.html": {"size": 32, "mimetype": "text/html"}}
    result.save(update_fields=["plugin", "output_files"])
    disallowed_url = reverse("admin:core_snapshot_preview", args=(snapshot.pk, "singlefile", "singlefile.html"))

    assert admin_client.get(disallowed_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


@pytest.mark.parametrize("matching_status", ["failed", "succeeded"])
def test_snapshot_result_health_filter_uses_live_status_rows(admin_client, snapshot, matching_status):
    from archivebox.core.models import ArchiveResult

    other_status = "failed" if matching_status == "succeeded" else "succeeded"
    for plugin, status in (
        ("title", matching_status),
        ("wget", matching_status),
        ("hashes", other_status),
    ):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            hook_name=f"on_Snapshot__50_{plugin}.py",
            status=status,
        )

    response = admin_client.get(
        reverse("admin:core_snapshot_changelist"),
        {"archiveresult_status": matching_status},
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 200
    assert snapshot in response.context["cl"].queryset
    assert response.context["cl"].result_count == 1

    # Two of four is not a majority. Subsequent requests must read current
    # result rows as a majority becomes a tie and then a majority again.
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="dns", status=other_status)
    response = admin_client.get(
        reverse("admin:core_snapshot_changelist"),
        {"archiveresult_status": matching_status},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert response.context["cl"].result_count == 0
    assert snapshot not in response.context["cl"].queryset

    result.status = matching_status
    result.save(update_fields=["status"])
    response = admin_client.get(
        reverse("admin:core_snapshot_changelist"),
        {"archiveresult_status": matching_status},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert response.context["cl"].result_count == 1
    assert snapshot in response.context["cl"].queryset


def test_snapshot_icons_reflect_live_results_without_stale_html_cache(snapshot):
    from archivebox.core.models import ArchiveResult

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="hashes",
        hook_name="on_Snapshot__93_hashes.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_files={"hashes.json": {"size": 10}},
    )

    assert "hashes" in str(snapshot.icons())
    ArchiveResult.objects.filter(pk=result.pk).update(status=ArchiveResult.StatusChoices.FAILED)
    assert "hashes" not in str(snapshot.icons())


def test_snapshot_admin_tag_editor_escapes_tag_json_script_breakout(admin_client, snapshot):
    from archivebox.core.models import Tag

    tag = Tag.objects.create(name="safe-tag")
    snapshot.tags.add(tag)
    malicious_name = '</script><script id="archivebox-tag-xss">window.__archivebox_tag_xss__=1</script>'
    Tag.objects.filter(pk=tag.pk).update(name=malicious_name)

    response = admin_client.get(reverse("admin:core_snapshot_change", args=[snapshot.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    body = response.content

    assert response.status_code == 200
    assert malicious_name.encode() not in body
    assert b'<script id="archivebox-tag-xss">' not in body
    assert b'\\u003C/script\\u003E\\u003Cscript id=\\"archivebox-tag-xss\\"\\u003E' in body
    assert b"&lt;/script&gt;&lt;script id=&quot;archivebox-tag-xss&quot;&gt;" in body


def test_snapshot_admin_shows_all_archive_results(admin_client, snapshot):
    from lxml.html import fromstring

    plugins = ["wget", "title", "screenshot", "readability", "pdf", "htmltotext", "headers", "favicon", "dom", "dns"]
    results = [snapshot.archiveresult_set.create(plugin=plugin) for plugin in plugins]

    response = admin_client.get(reverse("admin:core_snapshot_change", args=[snapshot.pk]), HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    (table,) = fromstring(response.content).find_class("archive-results-table")
    assert table.xpath(".//tr[@data-output-size]/td[1]/a/@href") == [
        reverse("admin:core_archiveresult_change", args=[result.pk]) for result in sorted(results, key=lambda result: result.plugin)
    ]
    assert len(table.xpath("./tbody/tr[not(@hidden)]")) == len(results)
    assert table.xpath('.//button[@aria-expanded="false"]/@aria-controls') == table.xpath("./tbody/tr[@hidden]/@id")
    assert "View all" not in table.text_content()


def test_snapshot_admin_sorts_archive_results(
    configured_snapshot_admin,
    browser_runtime,
    admin_user,
    snapshot,
    real_hash_projection,
    real_noresults_projection,
):
    from playwright.sync_api import expect, sync_playwright

    origin = configured_snapshot_admin.url
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(origin + reverse("admin:core_snapshot_change", args=[snapshot.pk]))
        table = page.locator(".archive-results-table")
        headers = table.locator("thead button")
        assert headers.all_text_contents() == [
            "Details",
            "Status",
            "Plugin",
            "Output",
            "Files",
            "Size",
            "Completed",
            "Process",
            "Machine",
            "Version",
        ]
        plugins = table.locator("tbody .archive-results-plugin")
        expect(plugins).to_have_text(["hashes", "parse_txt_urls"])
        table.locator("tbody .archive-results-output button").first.click()
        table.locator("thead .archive-results-plugin button").click()
        expect(plugins).to_have_text(["parse_txt_urls", "hashes"])
        expect(table.locator("tbody tr:last-child")).to_be_visible()
        expect(table.locator("tbody tr:last-child")).to_contain_text(str(real_hash_projection[1].pk))
        size = table.locator("thead .archive-results-size button")
        size.click()
        expect(plugins).to_have_text(["hashes", "parse_txt_urls"])
        size.press("Enter")
        expect(plugins).to_have_text(["parse_txt_urls", "hashes"])
        expect(table.locator("th[aria-sort]")).to_have_attribute("aria-sort", "ascending")
        expect(table.locator("th[aria-sort]")).to_have_text("Size")
        browser.close()


def test_snapshot_admin_archive_results_escape_extractor_output(admin_client, snapshot, real_hash_projection):
    from archivebox.core.models import ArchiveResult

    payload = '<img src=x onerror="window.__archivebox_archiveresult_xss__=1">'
    _process, result = real_hash_projection
    ArchiveResult.objects.filter(pk=result.pk).update(output_str=payload)

    response = admin_client.get(reverse("admin:core_snapshot_change", args=[snapshot.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    body = response.content

    assert response.status_code == 200
    assert payload.encode() not in body
    assert b'<img src=x onerror="window.__archivebox_archiveresult_xss__=1">' not in body
    assert b"&lt;img src=x onerror=&quot;window.__archivebox_archiveresult_xss__=1&quot;&gt;" in body


def test_snapshot_admin_archive_result_table_escapes_persisted_string_fields(admin_client, snapshot, real_hash_projection):
    from archivebox.core.models import ArchiveResult

    process, result = real_hash_projection
    machine = process.machine
    type(machine).objects.filter(pk=machine.pk).update(hostname='<script id="machine-xss">x</script>')
    type(process).objects.filter(pk=process.pk).update(pwd='/tmp/archivebox"><script id="pwd-xss">x</script>')
    ArchiveResult.objects.filter(pk=result.pk).update(
        output_files={'evil"><script id="file-xss">x</script>.txt': {"size": 12, "mimetype": "text/plain"}},
        output_str='hashes/evil"><script id="file-xss">x</script>.txt',
        plugin='<script id="plugin-xss">x</script>',
    )

    response = admin_client.get(reverse("admin:core_snapshot_change", args=[snapshot.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    body = response.content

    assert response.status_code == 200
    assert b'<script id="machine-xss">' not in body
    assert b'<script id="pwd-xss">' not in body
    assert b'<script id="file-xss">' not in body
    assert b'<script id="plugin-xss">' not in body
    assert b"&lt;script id=&quot;machine-xss&quot;&gt;" in body
    assert b"&lt;script id=&quot;pwd-xss&quot;&gt;" in body
    assert b"&lt;script id=&quot;file-xss&quot;&gt;" in body
    assert b"&lt;script id=&quot;plugin-xss&quot;&gt;" in body


def test_snapshot_changelist_bulk_permissions_action_updates_selected_snapshots(client, admin_user, crawl, snapshot):
    client.force_login(admin_user)
    url = reverse("admin:core_snapshot_changelist")

    response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

    assert response.status_code == 200
    assert b'value="set_snapshot_permissions"' in response.content
    assert "Permissions ▾".encode() in response.content
    assert b"Set Permissions" not in response.content

    response = client.post(
        url,
        {
            "action": "set_snapshot_permissions",
            "permissions": "private",
            ACTION_CHECKBOX_NAME: [str(snapshot.pk)],
            "index": "0",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    snapshot.refresh_from_db()
    assert snapshot.config["PERMISSIONS"] == "private"


@pytest.mark.parametrize("provider", ["chrome_extension_screenshot", "chrome_extension_viewport"])
def test_snapshot_admin_thumbnail_uses_extension_screenshot_when_standard_screenshot_missing(snapshot, real_hash_projection, provider):
    from archivebox.config.common import get_config
    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.models import ArchiveResult, Snapshot

    _process, result = real_hash_projection
    ArchiveResult.objects.filter(pk=result.pk).update(
        plugin=provider,
        output_files={
            "screenshot-1.png": {"size": 2},
            "screenshot.png": {"size": 1},
        },
    )

    admin = SnapshotAdmin(Snapshot, archivebox_admin)
    request = RequestFactory().get("/", HTTP_HOST="admin.archivebox.localhost:5797")
    setattr(request, "archivebox_config", get_config())
    admin.request = request

    result.refresh_from_db()
    snapshot._snapshot_card_results = [result]
    thumbnail = str(admin._render_thumbnail(snapshot))

    assert "<iframe" not in thumbnail
    assert re.search(rf'src="[^"]*{provider}/screenshot-1\.png\?', thumbnail)
    assert re.search(rf'data-fallbacks="[^"]*{provider}/screenshot\.png\?', thumbnail)


def test_snapshot_admin_attributes_new_tags_to_authenticated_user(client, snapshot, admin_user):
    from archivebox.core.models import Tag

    client.force_login(admin_user)
    response = client.post(
        reverse("admin:core_snapshot_change", args=[snapshot.pk]),
        {
            "url": snapshot.url,
            "title": snapshot.title or "",
            "tags_editor": "admin-created-tag",
            "status": snapshot.status,
            "retry_at": "",
            "bookmarked_at_0": snapshot.bookmarked_at.date().isoformat(),
            "bookmarked_at_1": snapshot.bookmarked_at.time().isoformat(),
            "crawl": str(snapshot.crawl_id),
            "config": '{"SAVE_ARCHIVE_DOT_ORG": "false"}',
            "notes": "",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302, response.context and response.context["adminform"].form.errors
    tag = Tag.objects.get(name="admin-created-tag")
    assert tag.created_by == admin_user
    assert snapshot.tags.filter(pk=tag.pk).exists()


class TestSnapshotProgressStats:
    """Tests for Snapshot.get_progress_stats() method."""

    def test_get_progress_stats_empty(self, snapshot):
        """Test progress stats with no archive results."""
        stats = snapshot.get_progress_stats()

        assert stats["total"] == 0
        assert stats["succeeded"] == 0
        assert stats["failed"] == 0
        assert stats["running"] == 0
        assert stats["pending"] == 0
        assert stats["percent"] == 0
        assert stats["output_size"] == 0
        assert stats["is_sealed"] is False

    def test_get_progress_stats_with_results(
        self,
        snapshot,
        real_hash_projection,
        real_parse_projection,
        real_failed_title_projection,
        running_wget_projection,
    ):
        """Test progress stats with various archive result statuses."""
        from archivebox.core.models import ArchiveResult

        succeeded_results = [real_hash_projection[1], real_parse_projection[1]]
        failed_result = real_failed_title_projection[1]
        started_result = running_wget_projection
        assert all(result.status == ArchiveResult.StatusChoices.SUCCEEDED for result in succeeded_results)
        assert failed_result.status == ArchiveResult.StatusChoices.FAILED
        assert started_result.status == ArchiveResult.StatusChoices.STARTED

        stats = snapshot.get_progress_stats()

        assert stats["total"] == 4
        assert stats["succeeded"] == 2
        assert stats["failed"] == 1
        assert stats["running"] == 1
        assert stats["output_size"] == sum(result.output_size for result in [*succeeded_results, failed_result, started_result])
        assert stats["percent"] == 75  # (2 succeeded + 1 failed) / 4 total

    def test_snapshot_admin_progress_uses_expected_hook_total_not_observed_result_count(
        self,
        snapshot,
        running_wget_projection,
    ):
        from archivebox.core.admin_site import archivebox_admin
        from archivebox.core.admin_snapshots import SnapshotAdmin
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.config.common import get_config
        from django.urls import resolve

        assert running_wget_projection.status == ArchiveResult.StatusChoices.STARTED

        prefetched_snapshot = Snapshot.objects.prefetch_related("archiveresult_set").get(pk=snapshot.pk)
        admin = SnapshotAdmin(Snapshot, archivebox_admin)
        request = RequestFactory().get("/", HTTP_HOST="archivebox.localhost:5797")
        request.resolver_match = resolve("/")
        setattr(request, "archivebox_config", get_config())
        admin.request = request
        expected_total = admin._get_expected_hook_total(prefetched_snapshot)

        stats = admin._get_progress_stats(prefetched_snapshot)
        html = str(admin.status_with_progress(prefetched_snapshot))

        assert expected_total > 1
        assert stats["total"] == expected_total
        assert stats["succeeded"] == 0
        assert stats["running"] == 1
        assert stats["pending"] == expected_total - 1
        assert stats["percent"] == 0
        assert f'title="0/{expected_total}"' in html
        assert re.fullmatch(r"<progress [^>]+></progress>", html)

    def test_paused_progress_matches_list(self, snapshot, django_assert_num_queries):
        from archivebox.core.list_results_util import load_snapshot_list_results

        snapshot.status = snapshot.StatusChoices.PAUSED
        snapshot.save()
        detail = snapshot.get_progress_stats()
        assert detail["is_sealed"] is False
        summary = load_snapshot_list_results([snapshot])[snapshot.pk]
        with django_assert_num_queries(0):
            assert snapshot.get_progress_stats(counts=summary.status_counts) == detail

    def test_get_progress_stats_sealed(self, snapshot):
        """Test progress stats for sealed snapshot."""
        from archivebox.core.models import Snapshot

        snapshot.status = Snapshot.StatusChoices.SEALED
        snapshot.save()

        stats = snapshot.get_progress_stats()
        assert stats["is_sealed"] is True

    @pytest.mark.parametrize(
        "result_status,downloaded,output_size,background,label",
        [
            (None, False, 0, "light-dark(#f3f4f6, var(--base))", "No capture"),
            (None, True, 0, "light-dark(#f3f4f6, var(--base))", "No outputs"),
            ("noresults", True, 0, "light-dark(#f3f4f6, var(--base))", "No outputs"),
            ("noresults", False, 0, "light-dark(#f3f4f6, var(--base))", "No outputs"),
            ("failed", True, 0, "light-dark(#fee2e2, #48282e)", "1 failed"),
            ("succeeded", False, 42, "light-dark(#d1fae5, #203e34)", "SEALED"),
            (None, False, 42, "light-dark(#d1fae5, #203e34)", "SEALED"),
        ],
    )
    def test_sealed_status_does_not_imply_saved_outputs(
        self,
        snapshot,
        django_assert_num_queries,
        result_status,
        downloaded,
        output_size,
        background,
        label,
    ):
        from django.utils import timezone

        from archivebox.core.admin_site import archivebox_admin
        from archivebox.core.admin_snapshots import SnapshotAdmin
        from archivebox.core.list_results_util import ListResult
        from archivebox.core.models import Snapshot
        from django.urls import resolve

        snapshot.status = Snapshot.StatusChoices.SEALED
        snapshot.output_size = output_size
        snapshot.downloaded_at = timezone.now() if downloaded else None
        # The changelist already projects these facts in one query for the page.
        snapshot._admin_output_results = [ListResult("", str(snapshot.pk), "wget", result_status, output_size, "")] if result_status else []
        admin = SnapshotAdmin(Snapshot, archivebox_admin)
        admin.request = RequestFactory().get("/admin/core/snapshot/")
        admin.request.resolver_match = resolve("/admin/core/snapshot/")
        with django_assert_num_queries(0):
            rendered = str(admin.status_with_progress(snapshot))
        assert f"background: {background}" in rendered
        assert f">{label}</span>" in rendered
        assert ("snapshot-status-no-outputs" in rendered) == (label != "SEALED")

    def test_archive_size_uses_materialized_output_size(self, snapshot, real_hash_projection):
        """archive_size should trust the materialized DB size without touching disk."""
        _process, result = real_hash_projection
        snapshot.refresh_from_db(fields=["output_size"])

        assert result.output_size > 0
        assert snapshot.archive_size == result.output_size

    def test_snapshot_serialization_exposes_output_size_alias(self, snapshot, real_hash_projection):
        """Snapshot serializers should expose output_size as an alias of archive_size."""
        _process, result = real_hash_projection
        snapshot.refresh_from_db(fields=["output_size"])

        assert snapshot.to_dict()["archive_size"] == result.output_size
        assert snapshot.to_dict()["output_size"] == result.output_size
        assert snapshot.to_dict()["status"] == snapshot.status
        assert snapshot.to_json()["archive_size"] == result.output_size
        assert snapshot.to_json()["output_size"] == result.output_size
        assert snapshot.to_csv(cols=["output_size"]) == str(result.output_size)
        assert next(csv.reader([snapshot.to_csv(cols=["status"])])) == ["started"]

    def test_is_archived_true_for_sealed_snapshot(self, snapshot):
        """Sealed snapshots should count as archived."""
        from archivebox.core.models import Snapshot

        snapshot.status = Snapshot.StatusChoices.SEALED
        snapshot.save(update_fields=["status", "modified_at"])

        assert snapshot.is_archived is True

    def test_discover_outputs_uses_output_file_metadata_size(self, snapshot, real_hash_projection):
        """discover_outputs should use output_files metadata before filesystem fallbacks."""
        from archivebox.core.models import ArchiveResult

        output_dir = Path(snapshot.output_dir) / "screenshot"
        output_dir.mkdir(parents=True, exist_ok=True)
        screenshot_file = output_dir / "screenshot.png"
        shutil.copyfile(REPO_ROOT / "docs" / "_static" / "icon.png", screenshot_file)

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(
            plugin="screenshot",
            output_str="",
            output_files={
                "screenshot.png": {
                    "size": screenshot_file.stat().st_size,
                    "mimetype": "image/png",
                    "extension": "png",
                },
            },
            output_size=0,
        )

        outputs = snapshot.discover_outputs(include_filesystem_fallback=False)
        screenshot_output = next(output for output in outputs if output["name"] == "screenshot")

        assert screenshot_output["path"] == "screenshot/screenshot.png"
        assert screenshot_output["size"] == screenshot_file.stat().st_size

    def test_media_helpers_use_output_file_metadata_without_disk(self, snapshot):
        """Template helpers should derive media lists and sizes from output_files metadata."""
        from archivebox.core.models import ArchiveResult
        from archivebox.core.templatetags.core_tags import _count_media_files, _list_media_files

        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            output_files={
                "video.mp4": {"size": 111, "mimetype": "video/mp4", "extension": "mp4"},
                "audio.mp3": {"size": 222, "mimetype": "audio/mpeg", "extension": "mp3"},
            },
            plugin="ytdlp",
        )

        assert not (Path(snapshot.output_dir) / "ytdlp").exists()
        assert _count_media_files(result) == 2
        assert _list_media_files(result) == [
            {
                "name": "video.mp4",
                "path": "ytdlp/video.mp4",
                "size": 111,
                "media_type": "video",
                "is_video": True,
                "is_audio": False,
                "is_browser_playable": True,
            },
            {
                "name": "audio.mp3",
                "path": "ytdlp/audio.mp3",
                "size": 222,
                "media_type": "audio",
                "is_video": False,
                "is_audio": True,
                "is_browser_playable": True,
            },
        ]

    def test_ytdlp_discover_outputs_prefers_browser_playable_video(self, snapshot):
        from archivebox.core.models import ArchiveResult

        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="ytdlp",
            status="succeeded",
            output_files={
                "thumbnail.jpg": {"size": 20_000, "mimetype": "image/jpeg", "extension": "jpg"},
                "large.mkv": {"size": 10_000, "mimetype": "video/x-matroska", "extension": "mkv"},
                "small.mp4": {"size": 111, "mimetype": "video/mp4", "extension": "mp4"},
            },
            output_size=30_111,
        )

        outputs = snapshot.discover_outputs(include_filesystem_fallback=False)
        ytdlp_output = next(output for output in outputs if output["name"] == "ytdlp")

        assert ytdlp_output["path"] == "ytdlp/small.mp4"

    def test_discover_outputs_falls_back_to_hashes_index_without_filesystem_walk(
        self,
        snapshot,
        real_hash_projection,
        cached_abxpkg_lib_dir,
    ):
        """Snapshots can render cards from the shipped hashes manifest when DB output_files are missing."""
        from archivebox.core.models import ArchiveResult

        _origin_process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(
            plugin="responses",
            output_str="141 responses",
            output_files={},
        )

        responses_dir = Path(snapshot.output_dir) / "responses"
        response_html = responses_dir / "all" / "20260323T073504__GET__example.com__.html"
        response_html.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "README.md", response_html)
        shutil.copyfile(REPO_ROOT / "README.md", responses_dir / "index.jsonl")

        process, _hash_result = _run_shipped_snapshot_hook(
            snapshot,
            plugin="hashes",
            hook_name="on_Snapshot__93_hashes.py",
            lib_dir=cached_abxpkg_lib_dir,
        )
        assert process.exit_code == 0, process.stderr
        assert (Path(snapshot.output_dir) / "hashes" / "hashes.json").is_file()

        outputs = snapshot.discover_outputs(include_filesystem_fallback=True)

        assert next(output for output in outputs if output["name"] == "responses")["path"] == (
            "responses/all/20260323T073504__GET__example.com__.html"
        )

    def test_discover_outputs_falls_back_to_filesystem_for_missing_db_and_hashes(self, snapshot):
        """Snapshot page can still recover cards from plugin dirs when DB metadata is missing."""
        responses_dir = Path(snapshot.output_dir) / "responses"
        (responses_dir / "all").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "README.md", responses_dir / "index.jsonl")
        shutil.copyfile(REPO_ROOT / "README.md", responses_dir / "all" / "20260323T073504__GET__example.com__.html")

        outputs = snapshot.discover_outputs(include_filesystem_fallback=True)

        assert next(output for output in outputs if output["name"] == "responses")["path"] == (
            "responses/all/20260323T073504__GET__example.com__.html"
        )

    def test_discover_outputs_before_capture_creates_directory(self, snapshot, admin_user):
        from archivebox.core.views import SnapshotView

        snapshot.status = "queued"
        snapshot.save(update_fields=["status"])
        assert not snapshot.output_dir.exists()
        request = RequestFactory().get(f"/{snapshot.url_path}?discover_outputs=1", HTTP_HOST=ADMIN_TEST_HOST)
        request.user = admin_user

        response = SnapshotView.render_live_index(request, snapshot)

        assert response.status_code == 200
        assert snapshot.discover_outputs() == []
        assert not snapshot.output_dir.exists()

    def test_output_discovery_preserves_real_scan_errors(self, tmp_path):
        from archivebox.core.models import ArchiveResult

        directory = tmp_path / "unreadable"
        directory.mkdir()
        directory.chmod(0)
        try:
            with pytest.raises(PermissionError):
                ArchiveResult._scan_output_file_map(directory)
        finally:
            directory.chmod(0o700)

    def test_embed_path_db_ignores_human_readable_output_messages(self, snapshot, real_failed_title_projection):
        _process, result = real_failed_title_projection

        assert result.embed_path_db() is None

    @pytest.mark.parametrize(
        "output_str",
        [
            ("wget/example.com/index.html"),
            (""),
        ],
    )
    def test_embed_path_db_selects_html_output(self, snapshot, real_hash_projection, output_str):
        from archivebox.core.models import ArchiveResult

        output_dir = Path(snapshot.output_dir) / "wget" / "example.com" / "assets" / "css"
        output_dir.mkdir(parents=True, exist_ok=True)
        (Path(snapshot.output_dir) / "wget" / "example.com" / "index.html").parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "README.md", Path(snapshot.output_dir) / "wget" / "example.com" / "index.html")
        shutil.copyfile(REPO_ROOT / "archivebox" / "templates" / "static" / "bootstrap.min.css", output_dir / "mobile.css")

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(
            plugin="wget",
            output_str=output_str,
            output_files={
                "example.com/assets/css/mobile.css": {"size": (output_dir / "mobile.css").stat().st_size, "mimetype": "text/css"},
                "example.com/index.html": {
                    "size": (Path(snapshot.output_dir) / "wget" / "example.com" / "index.html").stat().st_size,
                    "mimetype": "text/html",
                },
            },
        )
        result.refresh_from_db()

        assert result.embed_path_db() == "wget/example.com/index.html"

    def test_embed_path_db_rejects_mimetype_like_output_str(self, snapshot, real_hash_projection):
        from archivebox.core.models import ArchiveResult

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(plugin="staticfile", output_str="text/html", output_files={})
        result.refresh_from_db()

        assert result.embed_path_db() is None

    def test_embed_path_db_rejects_output_str_that_does_not_exist_on_disk(self, snapshot, real_hash_projection):
        from archivebox.core.models import ArchiveResult

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(plugin="dns", output_str="1.2.3.4", output_files={})
        result.refresh_from_db()

        assert result.embed_path_db() is None

    def test_embed_path_db_uses_output_file_fallbacks_without_disk_check(self, snapshot, real_hash_projection):
        from archivebox.core.models import ArchiveResult

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(
            plugin="responses",
            output_str="",
            output_files={
                "all/20260323T073504__GET__example.com__.html": {"size": 789, "mimetype": "text/html"},
            },
        )
        result.refresh_from_db()

        assert result.embed_path_db() == "responses/all/20260323T073504__GET__example.com__.html"

    def test_discover_outputs_keeps_jsonl_only_plugins_with_non_path_output_str(
        self,
        snapshot,
        real_hash_projection,
        real_noresults_projection,
    ):
        from archivebox.core.models import ArchiveResult

        _hash_process, dns_result = real_hash_projection
        _parse_process, ssl_result = real_noresults_projection
        ArchiveResult.objects.filter(pk=dns_result.pk).update(
            plugin="dns",
            output_str="1.2.3.4",
            output_files={"dns.jsonl": {"size": 1519, "mimetype": "application/jsonl"}},
        )
        ArchiveResult.objects.filter(pk=ssl_result.pk).update(
            plugin="sslcerts",
            output_str="WR2",
            output_files={"sslcerts.jsonl": {"size": 3138, "mimetype": "application/jsonl"}},
        )

        outputs = {output["name"]: output for output in snapshot.discover_outputs(include_filesystem_fallback=False)}

        assert outputs["dns"]["path"] == "dns/dns.jsonl"
        assert outputs["sslcerts"]["path"] == "sslcerts/sslcerts.jsonl"
        assert outputs["dns"]["is_metadata"] is True
        assert outputs["sslcerts"]["is_metadata"] is True

    def test_embed_path_uses_explicit_fallback_not_first_output_file(self, snapshot, real_hash_projection):
        from archivebox.core.models import ArchiveResult

        output_dir = Path(snapshot.output_dir) / "responses" / "all"
        output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / "README.md", output_dir / "20260323T073504__GET__example.com__.html")

        _process, result = real_hash_projection
        ArchiveResult.objects.filter(pk=result.pk).update(
            plugin="responses",
            output_str="141 responses",
            output_files={
                "all/20260323T073504__GET__example.com__app.js": {"size": 123, "mimetype": "application/javascript"},
                "all/20260323T073504__GET__example.com__.html": {"size": 789, "mimetype": "text/html"},
                "index.jsonl": {"size": 456, "mimetype": "application/jsonl"},
            },
        )
        result.refresh_from_db()

        assert result.embed_path_db() == "responses/all/20260323T073504__GET__example.com__.html"
        assert result.embed_path() == "responses/all/20260323T073504__GET__example.com__.html"

    def test_detail_page_auxiliary_items_include_failed_plugins(self, snapshot, real_failed_title_projection):
        _process, result = real_failed_title_projection

        loose_items, failed_items = snapshot.get_detail_page_auxiliary_items(outputs=[])

        assert loose_items == []
        assert failed_items == [
            {
                "name": f"{result.plugin} (failed)",
                "path": result.plugin,
                "is_dir": True,
                "size": result.output_size,
            },
        ]

    def test_detail_page_auxiliary_items_include_hidden_failed_plugins(self, snapshot, real_failed_title_projection):
        _process, result = real_failed_title_projection

        _, failed_items = snapshot.get_detail_page_auxiliary_items(outputs=[])

        assert failed_items == [
            {
                "name": f"{result.plugin} (failed)",
                "path": result.plugin,
                "is_dir": True,
                "size": result.output_size,
            },
        ]

    def test_detail_page_auxiliary_items_exclude_noresults_and_skipped(
        self,
        snapshot,
        real_noresults_projection,
        real_skipped_hash_projection,
    ):
        from archivebox.core.models import ArchiveResult

        assert real_noresults_projection[1].status == ArchiveResult.StatusChoices.NORESULTS
        assert real_skipped_hash_projection[1].status == ArchiveResult.StatusChoices.SKIPPED

        _, failed_items = snapshot.get_detail_page_auxiliary_items(outputs=[])

        assert failed_items == []

    def test_plugin_full_renders_db_embed_path(self, snapshot, real_hash_projection):
        from archivebox.core.templatetags import core_tags

        _process, result = real_hash_projection
        embed_path = result.embed_path_db()
        assert embed_path is not None

        html = str(core_tags.plugin_full(Context({"request": None}), result))

        assert embed_path in html
        assert 'class="abx-output-icon abx-output-icon--hashes"' in html
        # The viewer fetches raw data; its View raw action may use preview=1.
        output_url = re.search(r"const output\s*=\s*new URL\('([^']+)'", html)
        assert output_url is not None
        assert output_url.group(1).endswith(embed_path)
        assert "?" not in output_url.group(1)
        assert html != "http://snap-ffa4215f6d64.archivebox.localhost:5797"

    def test_plugin_full_returns_empty_for_none_result(self):
        from archivebox.core.templatetags import core_tags

        assert core_tags.plugin_full({"request": None}, None) == ""

    def test_write_html_details_succeeds_with_index_only_fallback_output(self, snapshot, browser_runtime):
        from playwright.sync_api import expect, sync_playwright

        output_dir = Path(snapshot.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        snapshot.write_index_jsonl()
        assert {json.loads(line)["type"] for line in (output_dir / "index.jsonl").read_text().splitlines()} >= {"Snapshot", "Crawl"}

        snapshot.write_html_details()

        rendered = (output_dir / "index.html").read_text(encoding="utf-8")

        assert "full-page-iframe" in rendered
        assert "index.jsonl?preview=1" in rendered
        assert "height: calc(100vh - 210px)" not in rendered
        assert "iframe-large" not in rendered
        assert 'class="header-toggle header-toggle-trigger"' not in rendered
        assert "event.preventDefault()" in rendered
        assert rendered.count("document.querySelector('.header-top').addEventListener('click', (event) => {") == 1
        assert "handleSnapshotHeaderToggle(event)" in rendered

        # Portable exports must retain a working index-only preview and the
        # same document-scrolling shell as the live view, without external stylesheets.
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=browser_runtime["chrome_args"],
            )
            page = browser.new_page()
            page.goto((output_dir / "index.html").as_uri())
            frame = page.locator("#main-frame")
            expect(frame).to_have_attribute("src", re.compile(r"index\.jsonl\?preview=1"))
            toggle = page.get_by_role("button", name="Toggle saved outputs", exact=True)
            for width, height in ((1440, 1000), (390, 844), (640, 360)):
                page.set_viewport_size({"width": width, "height": height})
                for expanded in (True, False, True):
                    if toggle.get_attribute("aria-expanded") != str(expanded).lower():
                        toggle.click()
                    expect(toggle).to_have_attribute("aria-expanded", str(expanded).lower())
                    page.evaluate("scrollTo(0, 0)")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    assert require(page.locator(".header-top").bounding_box())["y"] == 0
                    box = frame.bounding_box()
                    assert box is not None
                    assert box["height"] > 0
                    assert box["y"] >= require(page.locator("header").bounding_box())["height"] - 1
                    expect(toggle).to_be_in_viewport()
                    frame.scroll_into_view_if_needed()
                    expect(frame).to_be_in_viewport()
            browser.close()

    def test_static_snapshot_detail_uses_same_output_cards_with_relative_files(
        self,
        snapshot,
        admin_user,
        recursive_test_site,
        cached_abxpkg_lib_dir,
    ):
        from archivebox.config import CONSTANTS
        from archivebox.core.views import SnapshotView

        snapshot.url = recursive_test_site["root_url"]
        snapshot.save(update_fields=["url"])
        _wget_process, wget_result = _run_shipped_snapshot_hook(
            snapshot,
            plugin="wget",
            hook_name="on_Snapshot__35_wget.finite.bg.py",
            lib_dir=cached_abxpkg_lib_dir,
        )
        _favicon_process, favicon_result = _run_shipped_snapshot_hook(
            snapshot,
            plugin="favicon",
            hook_name="on_Snapshot__37_favicon.finite.bg.py",
            lib_dir=cached_abxpkg_lib_dir,
        )
        assert wget_result is not None
        assert wget_result.status == "succeeded"
        assert favicon_result is not None
        assert favicon_result.status == "succeeded"
        output_path = wget_result.embed_path()
        assert output_path and (Path(snapshot.output_dir) / output_path).is_file()

        output_dir = Path(snapshot.output_dir)
        request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
        request.user = admin_user
        live_html = SnapshotView.render_live_index(request, snapshot).content.decode()

        snapshot.write_html_details()
        snapshot.write_json_details()
        static_html = (output_dir / "index.html").read_text(encoding="utf-8")
        static_json = json.loads((output_dir / "index.json").read_text(encoding="utf-8"))

        # The inline CSS also contains selectors for individual plugins.
        from lxml import html

        static_cards = html.fromstring(static_html).xpath("//div/@data-plugin-name")
        live_cards = html.fromstring(live_html).xpath("//div/@data-plugin-name")
        assert static_cards == [wget_result.plugin, favicon_result.plugin]
        assert live_cards == static_cards
        assert f'data-plugin-name="{wget_result.plugin}"' in static_html
        assert f'href="./{output_path}"' in static_html
        assert f'data-output-path="{output_path}"' in static_html
        assert 'src="./favicon/favicon.ico"' in static_html
        assert 'src="./favicon/favicon.ico?raw=1"' not in static_html
        root_href = os.path.relpath(CONSTANTS.DATA_DIR, start=output_dir).replace(os.sep, "/")
        assert f'href="{root_href}/index.html" class="header-archivebox"' in static_html
        assert f"/snapshot/{snapshot.id.hex}" not in static_html
        assert "/static/jquery.min.js" not in static_html
        assert static_json["archive_path"].startswith("archive/users/")
        assert static_json["archive_url"] == f"./{static_json['archive_path']}/index.html"

    def test_output_cards_use_consistent_preview_grid_rows(self):
        template = (REPO_ROOT / "archivebox" / "templates" / "core" / "snapshot.html").read_text()
        thumb_grid_css = template.split(".thumb-grid {", 1)[1].split("}", 1)[0]
        thumb_card_css = template.split(".thumb-card {", 1)[1].split("}", 1)[0]
        auxiliary_card_css = template.split(".thumb-card:not([data-plugin-name]) {", 1)[1].split("}", 1)[0]

        assert "display: grid;" in thumb_grid_css
        assert "grid-template-columns: repeat(auto-fit, minmax(clamp(180px, 14vw, 250px), 1fr));" in thumb_grid_css
        assert "grid-auto-flow: row dense;" in thumb_grid_css
        assert "grid-auto-rows: 42px;" in thumb_grid_css
        assert "grid-row: span 3;" in thumb_card_css
        assert "order: 1;" in auxiliary_card_css
        assert ".thumb-card:has([data-compact])" not in template


class TestSnapshotOutputDeletion:
    @staticmethod
    def _create_output(snapshot, *, plugin="screenshot", hook_name="on_Snapshot__50_screenshot.py", size=11):
        from archivebox.core.models import ArchiveResult

        output_dir = Path(snapshot.output_dir) / plugin
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / "output.png"
        output_path.write_bytes(b"x" * size)
        return ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            hook_name=hook_name,
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            output_str="output.png",
            output_files={"output.png": {"size": size, "mimetype": "image/png"}},
            output_size=size,
        )

    def test_snapshot_detail_only_shows_delete_controls_to_superusers(self, snapshot, admin_user):
        from archivebox.core.views import SnapshotView

        result = self._create_output(snapshot)
        request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST=ADMIN_TEST_HOST)
        request.user = admin_user

        html = SnapshotView.render_live_index(request, snapshot).content.decode()

        assert f'data-archive-result-ids="{result.id}"' in html
        assert 'title="Delete this output"' in html
        assert 'data-delete-handoff="1"' in html
        assert "const queuedOutputIds = new Set()" in html
        assert "window.location.assign(deleteUrl)" in html
        assert "/admin/core/archiveresult/" in html
        assert "[deleting]" in html
        assert ">×</button>" in html
        assert "delete-output-csrf" not in html
        assert "[data-archive-result-ids]:hover" in html
        assert "[data-archive-result-ids].delete-pending" in html
        assert "button.classList.toggle('delete-pending', queued)" in html

        request.user = AnonymousUser()
        anonymous_html = SnapshotView.render_live_index(request, snapshot).content.decode()
        assert 'aria-label="Edit snapshot"' not in anonymous_html
        assert "data-archive-result-ids" not in anonymous_html
        assert 'title="Delete this output"' not in anonymous_html

        request.COOKIES[ADMIN_LOGIN_HINT_COOKIE] = "1"
        hinted_html = SnapshotView.render_live_index(request, snapshot).content.decode()
        assert 'aria-label="Edit snapshot"' in hinted_html
        assert f'data-archive-result-ids="{result.id}"' in hinted_html
        assert "delete-output-csrf" not in hinted_html
        assert "fetch(deleteUrl" not in hinted_html

    def test_empty_snapshot_edit_links_use_the_same_admin_login_hint(self, snapshot):
        from archivebox.core.views import SnapshotView

        request = RequestFactory().get(f"/{snapshot.url_path}/index.html", HTTP_HOST="web.archivebox.localhost:5797")
        request.user = AnonymousUser()
        change_path = reverse("admin:core_snapshot_change", args=[snapshot.pk])
        anonymous = SnapshotView.render_live_index(request, snapshot).content.decode()
        assert change_path not in anonymous
        request.COOKIES[ADMIN_LOGIN_HINT_COOKIE] = "1"
        html = SnapshotView.render_live_index(request, snapshot).content.decode()
        assert html.count(f'href="http://{ADMIN_TEST_HOST}{change_path}"') == 2
        assert "Edit in admin" in html

    def test_snapshot_delete_handoff_requires_superuser_confirmation_then_uses_standard_admin_action(self, client, snapshot, admin_user):
        from archivebox.core.models import ArchiveResult

        result = self._create_output(snapshot)
        delete_url = reverse("admin:core_archiveresult_changelist")
        handoff_query = {
            "action": "delete_selected",
            ACTION_CHECKBOX_NAME: str(result.id),
            "snapshot": str(snapshot.id),
        }

        logged_out = client.get(delete_url, handoff_query, HTTP_HOST=ADMIN_TEST_HOST)
        assert logged_out.status_code == 302
        assert ArchiveResult.objects.filter(pk=result.pk).exists()

        staff_user = admin_user.__class__.objects.create_user(username="output-reviewer", password="testpassword", is_staff=True)
        client.force_login(staff_user)
        denied = client.get(delete_url, handoff_query, HTTP_HOST=ADMIN_TEST_HOST)
        assert denied.status_code == 403
        assert ArchiveResult.objects.filter(pk=result.pk).exists()

        client.force_login(admin_user)
        confirmation = client.get(delete_url, handoff_query, HTTP_HOST=ADMIN_TEST_HOST)
        confirmation_html = confirmation.content.decode()
        assert confirmation.status_code == 200
        assert "Yes, I’m sure" in confirmation_html
        assert f'name="{ACTION_CHECKBOX_NAME}" value="{result.id}"' in confirmation_html
        assert confirmation["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in confirmation["Content-Security-Policy"]
        assert ArchiveResult.objects.filter(pk=result.pk).exists()

        confirmed = client.post(
            f"{delete_url}?action=delete_selected&{ACTION_CHECKBOX_NAME}={result.id}&snapshot={snapshot.id}",
            {
                "action": "delete_selected",
                "post": "yes",
                ACTION_CHECKBOX_NAME: str(result.id),
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert confirmed.status_code == 302
        assert not ArchiveResult.objects.filter(pk=result.pk).exists()
        assert str(snapshot.id).replace("-", "")[-12:] in confirmed["Location"]

    def test_batch_delete_removes_plugin_rows_files_and_refreshes_snapshot_size(self, client, snapshot, admin_user):
        from archivebox.core.models import ArchiveResult

        first = self._create_output(snapshot, size=11)
        second = self._create_output(snapshot, hook_name="on_Snapshot__51_screenshot_retry.py", size=13)
        kept = self._create_output(snapshot, plugin="pdf", hook_name="on_Snapshot__60_pdf.py", size=7)
        deleted_dir = Path(first.output_dir)
        kept_dir = Path(kept.output_dir)
        hashes_dir = Path(snapshot.output_dir) / "hashes"
        hashes_dir.mkdir(parents=True, exist_ok=True)
        (hashes_dir / "hashes.json").write_text(
            json.dumps({"files": [{"path": "screenshot/output.png", "size": 13}]}),
        )

        delete_url = reverse("admin:core_archiveresult_changelist")
        delete_data = {
            "action": "delete_selected",
            "post": "yes",
            ACTION_CHECKBOX_NAME: [str(first.id), str(second.id)],
        }
        denied = client.post(
            delete_url,
            delete_data,
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert denied.status_code == 302
        assert deleted_dir.exists()

        client.force_login(admin_user)
        response = client.post(
            delete_url,
            delete_data,
            HTTP_HOST=ADMIN_TEST_HOST,
        )

        assert response.status_code == 302
        assert not ArchiveResult.objects.filter(pk__in=[first.pk, second.pk]).exists()
        assert ArchiveResult.objects.filter(pk=kept.pk).exists()
        assert not deleted_dir.exists()
        assert kept_dir.exists()
        snapshot.refresh_from_db()
        assert snapshot.output_size == 7
        assert "screenshot" not in {output["name"] for output in snapshot.discover_outputs()}
        assert '"plugin": "screenshot"' not in (Path(snapshot.output_dir) / "index.jsonl").read_text()

    def test_admin_inline_shows_sortable_output_sizes_and_delete_controls(self, client, snapshot, admin_user):
        first = self._create_output(snapshot, plugin="screenshot", size=11)
        second = self._create_output(snapshot, plugin="pdf", hook_name="on_Snapshot__60_pdf.py", size=2048)
        assert client.login(username=admin_user.username, password="testpassword")

        response = client.get(
            reverse("admin:core_snapshot_change", args=[snapshot.pk]),
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        html = response.content.decode()

        assert response.status_code == 200
        assert "data-output-size-sort" in html
        assert 'data-output-size="11"' in html
        assert 'data-output-size="2048"' in html
        assert "11 B" in html
        assert "2 KB" in html
        assert f'data-archive-result-ids="{first.id}"' in html
        assert f'data-archive-result-ids="{second.id}"' in html
        assert html.count('title="Delete this output"') == 2
        assert reverse("admin:core_archiveresult_changelist") in html
        assert "const queuedOutputIds = new Set()" in html
        assert "action: 'delete_selected'" in html
        assert ">×</button>" in html
        assert "button.classList.toggle('delete-pending', queued)" in html


class TestAdminSnapshotListView:
    """Tests for the admin snapshot list view."""

    def test_list_view_renders(self, client, admin_user):
        """Test that the list view renders successfully."""
        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200

    def test_list_view_with_snapshots(self, client, admin_user, snapshot):
        """Test list view with snapshots displays them."""
        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"example.com" in response.content

    def test_list_view_renders_titleless_snapshot(self, client, admin_user, snapshot):
        """Title-less snapshots should render their URL."""
        from archivebox.core.models import Snapshot

        Snapshot.objects.filter(pk=snapshot.pk).update(title="")

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"example.com" in response.content

    def test_list_view_renders_snapshot_link(self, client, admin_user, snapshot):
        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"example.com" in response.content
        assert str(snapshot.pk).encode() in response.content

    def test_list_view_renders_archive_result_plugin(self, client, admin_user, snapshot, real_hash_projection):
        _process, result = real_hash_projection

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert result.plugin.encode() in response.content

    def test_list_view_uses_complete_bulk_progress_stats_without_per_snapshot_queries(self, client, admin_user, snapshot, crawl):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from archivebox.core.models import ArchiveResult, Snapshot

        snapshot.status = Snapshot.StatusChoices.STARTED
        snapshot.save(update_fields=["status", "modified_at"])
        for plugin, status, output_size in (
            ("screenshot", ArchiveResult.StatusChoices.SUCCEEDED, 1024),
            ("title", ArchiveResult.StatusChoices.FAILED, 0),
            ("wget", ArchiveResult.StatusChoices.STARTED, 0),
            ("hashes", ArchiveResult.StatusChoices.SKIPPED, 0),
        ):
            ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin=plugin,
                hook_name=f"on_Snapshot__50_{plugin}.py",
                status=status,
                output_size=output_size,
                output_files={"screenshot.png": {"size": output_size}} if output_size else {},
            )

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        # The first admin request provisions per-process rows (machine, API token).
        assert client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
        with CaptureQueriesContext(connection) as single_snapshot_queries:
            response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        rendered_snapshot = next(obj for obj in response.context["cl"].result_list if obj.pk == snapshot.pk)
        assert rendered_snapshot.__dict__["_admin_progress_stats"] == {
            "total": 4,
            "observed_total": 4,
            "succeeded": 1,
            "failed": 1,
            "running": 1,
            "pending": 0,
            "skipped": 1,
            "noresults": 0,
            "percent": 75,
            "output_size": rendered_snapshot.output_size,
            "is_sealed": False,
        }
        assert "_admin_archiveresults" not in rendered_snapshot.__dict__
        output_results = rendered_snapshot.__dict__["_admin_output_results"]
        assert [result.plugin for result in output_results] == ["hashes", "screenshot", "title", "wget"]
        preview_url = reverse("admin:core_snapshot_preview", args=(snapshot.pk, "screenshot", "screenshot.png"))
        assert f'src="{preview_url}?'.encode() in response.content
        # Rows the list never renders must not ship their output manifest:
        # responses/wget manifests can hold thousands of entries per row.
        unrendered_results = [
            result for result in rendered_snapshot.__dict__["_snapshot_card_results"] if result.plugin in {"title", "wget", "hashes"}
        ]
        assert len(unrendered_results) == 3
        # They are plain value rows that never received a manifest to resolve from.
        for result in unrendered_results:
            with pytest.raises(LookupError, match="not loaded for this list page"):
                result.embed_path()

        additional_snapshots = [
            Snapshot.objects.create(
                url=f"https://progress-{index}.example.com",
                crawl=crawl,
                status=Snapshot.StatusChoices.STARTED,
                title=f"Progress {index}",
            )
            for index in range(5)
        ]
        ArchiveResult.objects.bulk_create(
            [
                ArchiveResult(
                    snapshot=additional_snapshot,
                    plugin=plugin,
                    hook_name=f"on_Snapshot__50_{plugin}.py",
                    status=status,
                    output_size=output_size,
                    output_files={"screenshot.png": {"size": output_size}} if output_size else {},
                )
                for additional_snapshot in additional_snapshots
                for plugin, status, output_size in (
                    ("wget", ArchiveResult.StatusChoices.STARTED, 0),
                    ("screenshot", ArchiveResult.StatusChoices.SUCCEEDED, 2048),
                )
            ],
        )
        with CaptureQueriesContext(connection) as many_snapshot_queries:
            many_response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert many_response.status_code == 200
        assert many_response.content.count(b"/preview/screenshot/screenshot.png?") == 6
        assert b"/_card/" not in many_response.content
        single_result_queries = [query for query in single_snapshot_queries.captured_queries if 'FROM "core_archiveresult"' in query["sql"]]
        many_result_queries = [query for query in many_snapshot_queries.captured_queries if 'FROM "core_archiveresult"' in query["sql"]]
        # Status totals, file icons, and preview candidates share one bulk query.
        assert len(single_result_queries) == len(many_result_queries) == 1
        # Thumbnails and icons render from the page rows; extra rows add no per-row queries.
        assert len(single_snapshot_queries.captured_queries) == len(many_snapshot_queries.captured_queries)

    def test_list_view_uses_prefetched_tags_without_row_queries(self, client, admin_user, crawl, db):
        """The changelist should bulk fetch the tag fields used by the editor."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from archivebox.core.models import Snapshot, Tag

        tags = [Tag.objects.create(name=f"perf-tag-{idx}") for idx in range(3)]
        for idx in range(5):
            snap = Snapshot.objects.create(
                url=f"https://example.com/{idx}",
                crawl=crawl,
                status=Snapshot.StatusChoices.STARTED,
                title=f"Title {idx}",
            )
            snap.tags.add(*tags[: (idx % 3) + 1])

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        tag_queries = [
            query["sql"]
            for query in ctx.captured_queries
            if 'FROM "core_tag"' in query["sql"] and '"core_snapshot_tags"."snapshot_id"' in query["sql"]
        ]
        assert len(tag_queries) == 1
        assert '"core_snapshot_tags"."snapshot_id" IN' in tag_queries[0]
        assert '"core_tag"."id", "core_tag"."name" FROM' in tag_queries[0]
        for tag in tags:
            assert f'data-tag="{tag.name}"'.encode() in response.content

    def test_grid_view_renders(self, client, admin_user, snapshot):
        """Test that the grid view renders successfully."""
        client.force_login(admin_user)
        url = reverse("admin:grid")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b'<section class="cards">' in response.content
        assert snapshot.url.encode() in response.content

    def test_grid_card_component_order(self, client, admin_user, snapshot, real_hash_projection):
        """Snapshot cards keep title and selection above URL, preview, tags, and date."""
        from archivebox.core.models import Tag

        _process, result = real_hash_projection
        assert result.output_size > 0

        snapshot.title = "Example Snapshot"
        snapshot.status = snapshot.StatusChoices.SEALED
        snapshot.save(update_fields=["title", "status", "modified_at"])
        snapshot.tags.add(Tag.objects.create(name="research"))

        client.force_login(admin_user)
        response = client.get(reverse("admin:grid"), HTTP_HOST=ADMIN_TEST_HOST)
        body = response.content.decode()

        assert response.status_code == 200
        assert "🗄" not in body
        assert body.index('class="title-text"') < body.index('name="_selected_action"')
        assert body.index('name="_selected_action"') < body.index('class="card-url"')
        assert body.index('class="card-url"') < body.index('class="card-media"')
        assert body.index('class="card-media"') < body.index('class="card-tags"')
        assert body.index('class="card-tags"') < body.index('class="card-date"')
        assert "research" in body

    def test_view_mode_switcher_present(self, client, admin_user, snapshot):
        """Desktop and mobile offer the same installed snapshot views."""
        from lxml.html import fromstring

        from archivebox.core.models import ArchiveResult
        from archivebox.plugins.discovery import get_snapshot_list_views

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        document = fromstring(response.content)
        (switcher,) = document.xpath('//select[@id="snapshot-view-toggle"]')
        assert switcher.value == "list"
        views = get_snapshot_list_views()
        assert switcher.xpath("option/@value") == list(views)
        assert switcher.xpath("option/text()") == [view["title"] for view in views.values()]
        (menu,) = document.xpath('//*[@id="library-mode-menu"]')
        assert not menu.xpath(".//select")
        buttons = menu.xpath('./*[@role="group"][last()]/button[@role="menuitemradio"]')
        assert [button.get("value") for button in buttons] == list(views)
        assert [button.findtext("span") for button in buttons] == [views[name]["title"] for name in views]
        for button in buttons:
            name = button.get("value")
            if name in ("grid", "list", "vidgrid") or views[name]["icon"]:
                assert button.xpath('./svg[@aria-hidden="true"]')
        assert [button.get("value") for button in buttons if button.get("aria-checked") == "true"] == ["list"]
        assert reverse("admin:grid").encode() in response.content

        assert list(views)[:2] == ["list", "grid"]
        article = None
        if "articlegrid" in views:
            assert list(views)[:4] == ["list", "grid", "vidgrid", "articlegrid"]
            assert views["articlegrid"]["title"] == "Articles"
            assert views["articlegrid"]["query"] == "filetype:article"
            article = ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin="defuddle",
                status="succeeded",
                output_str="defuddle/content.html",
                output_files={"content.html": {"size": 3100}, "content.txt": {"size": 1200}},
            )
        for name, mode in views.items():
            if not mode["plugin"]:
                continue
            title = mode["template"].with_name("title.txt")
            if title.is_file():
                assert switcher.xpath("option[@value=$name]/text()", name=name) == [title.read_text().strip()]
            elif name == "vidgrid":
                assert switcher.xpath("option[@value=$name]/text()", name=name) == ["Video Grid"]
            query = mode["query"]
            assert switcher.xpath("option[@value=$name]/@data-query", name=name) == [query]
            assert menu.xpath(".//button[@value=$name]/@data-query", name=name) == [query]
            view = client.get(url, {"viewer": name}, HTTP_HOST=ADMIN_TEST_HOST)
            if query:
                assert view.status_code == 302
                assert parse_qs(urlsplit(view.url).query) == {"viewer": [name], "q": [query]}
                view = client.get(view.url, HTTP_HOST=ADMIN_TEST_HOST)
            assert view.status_code == 200
            document = fromstring(view.content)
            assert document.get_element_by_id("snapshot-view-toggle").value == name
            assert document.xpath('//*[@id="library-mode-menu"]//button[@aria-checked="true"]/@value') == [name]
            if name == "articlegrid":
                (card,) = document.find_class("card")
                assert card.find_class("card-url")[0].get("href") == snapshot.url
                (preview,) = card.find_class("card-thumbnail")
                assert preview.get("href").endswith("?header=collapsed#defuddle/content.html")
                assert card.find_class("card-title")[0].find("a").get("href") == preview.get("href")
                assert article is not None
                assert f"/_card/{article.pk}?" in preview.find(".//iframe").get("src")

    def test_change_view_renders_real_redo_failed_action(self, client, admin_user, snapshot):
        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_change", args=[snapshot.pk])
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert f"/admin/core/snapshot/{snapshot.pk}/redo-failed/".encode() in response.content

    def test_change_view_reuses_resolved_snapshot_for_progress_context(self, client, admin_user, snapshot):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        snapshot.status = snapshot.StatusChoices.STARTED
        snapshot.__class__.objects.filter(pk=snapshot.pk).update(status=snapshot.status)
        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_change", args=[snapshot.pk])

        with CaptureQueriesContext(connection) as captured_queries:
            response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        snapshot_reads = [
            query["sql"]
            for query in captured_queries
            if 'FROM "core_snapshot"' in query["sql"] and '"core_snapshot"."id" =' in query["sql"]
        ]
        assert response.status_code == 200
        assert response.context["progress_auto_expand"] is True
        assert response.context["progress_endpoint"].endswith(f"?snapshot_id={snapshot.pk}")
        assert len(snapshot_reads) == 1

    @pytest.mark.parametrize(
        ("mode", "host"),
        [
            ("safe-subdomains-fullreplay", "web.archivebox.localhost:5797"),
            ("safe-onedomain-nojsreplay", "archivebox.localhost:5797"),
        ],
    )
    def test_snapshot_view_url_uses_canonical_live_detail_url_for_mode(self, snapshot, mode, host):
        from archivebox.core.admin_site import archivebox_admin
        from archivebox.core.admin_snapshots import SnapshotAdmin
        from archivebox.config.common import get_config

        admin = SnapshotAdmin(snapshot.__class__, archivebox_admin)

        request = RequestFactory().get("/", HTTP_HOST="admin.archivebox.localhost:5797")
        setattr(request, "archivebox_config", get_config(overrides={"SERVER_SECURITY_MODE": mode}))
        admin.request = request
        assert admin.get_snapshot_view_url(snapshot) == f"http://{host}/{snapshot.archive_path_from_db}"

    def test_find_snapshots_for_url_matches_fragment_suffixed_variants(self, crawl, db):
        from archivebox.core.models import Snapshot
        from archivebox.core.views import SnapshotView

        canonical = Snapshot.objects.create(
            url="https://example.com/page",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
        )
        old_variant = Snapshot.objects.create(
            url="https://example.com/page#2026-03-23T12:34:56",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
        )

        matches = list(SnapshotView.find_snapshots_for_url(canonical.url).order_by("url"))

        assert [snap.url for snap in matches] == [canonical.url, old_variant.url]

    def test_change_view_renders_readonly_tag_pills_near_title(self, client, admin_user, snapshot, django_user_model):
        from django.contrib.auth.models import Permission
        from lxml.html import fromstring

        from archivebox.core.models import Tag

        tag = Tag.objects.create(name="Alpha Research")
        snapshot.tags.add(tag)

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_change", args=[snapshot.pk])
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"Alpha Research" in response.content
        document = fromstring(response.content)
        (tags,) = document.xpath('//input[@name="tags_editor"]/@value')
        assert set(tags.split(",")) == {"Alpha Research", "alpha", "beta"}
        assert not document.find_class("tag-editor-inline")
        assert len(document.xpath('//a[contains(@href, "/delete/") and @role="button"]')) == 1
        for action in ("resnapshot_snapshot", "overwrite_snapshots"):
            assert document.xpath(f'//form[@method="post"]/input[@name="action" and @value="{action}"]')

        # View-only staff still need the linked tags without an editable input.
        viewer = django_user_model.objects.create_user(username="snapshot-viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_snapshot", content_type__app_label="core"))
        client.force_login(viewer)
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert b"Alpha Research" in response.content
        assert b'name="tags_editor"' not in response.content
        assert b"/redo-failed/" not in response.content
        assert b"tag-editor-inline readonly" in response.content
        assert b'data-readonly="1"' in response.content

    def test_redo_failed_action_requeues_snapshot(self, client, admin_user, snapshot, real_failed_title_projection):
        from archivebox.core.models import ArchiveResult

        _process, failed = real_failed_title_projection

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_redo_failed", args=[snapshot.pk])
        response = client.post(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 302
        assert response["Location"].endswith(f"/admin/core/snapshot/{snapshot.pk}/change/")
        failed.refresh_from_db()
        snapshot.refresh_from_db()
        assert failed.status == ArchiveResult.StatusChoices.FAILED
        assert snapshot.status == snapshot.StatusChoices.QUEUED
        assert "RETRY_PLUGINS" not in snapshot.config

    def test_list_redo_failed_action_requeues_whole_snapshot(
        self,
        client,
        admin_user,
        snapshot,
        real_failed_title_projection,
        cached_abxpkg_lib_dir,
    ):
        from archivebox.core.models import ArchiveResult

        _failed_process, failed = real_failed_title_projection
        snapshot.output_dir.mkdir(parents=True, exist_ok=True)
        (snapshot.output_dir / "source.txt").write_text("real successful retry peer", encoding="utf-8")
        _success_process, succeeded = _run_shipped_snapshot_hook(
            snapshot,
            plugin="hashes",
            hook_name="on_Snapshot__93_hashes.py",
            lib_dir=cached_abxpkg_lib_dir,
        )
        assert succeeded is not None
        succeeded_output = succeeded.output_str

        client.force_login(admin_user)
        response = client.post(
            reverse("admin:core_snapshot_changelist"),
            {
                "action": "update_snapshots",
                "_selected_action": [str(snapshot.pk)],
                "index": "0",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )

        assert response.status_code == 302
        failed.refresh_from_db()
        succeeded.refresh_from_db()
        snapshot.refresh_from_db()
        assert failed.status == ArchiveResult.StatusChoices.FAILED
        assert failed.output_str
        assert succeeded.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert succeeded.output_str == succeeded_output
        assert snapshot.status == snapshot.StatusChoices.QUEUED
        assert "RETRY_PLUGINS" not in snapshot.config

    def test_archive_now_action_uses_original_snapshot_url_without_timestamp_suffix(self, client, admin_user, snapshot):
        from archivebox.crawls.models import Crawl

        existing_crawl_ids = set(Crawl.objects.values_list("id", flat=True))
        snapshot.url = "https://example.com/path#section-1"
        snapshot.save(update_fields=["url"])

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.post(
            url,
            {
                "action": "resnapshot_snapshot",
                "_selected_action": [str(snapshot.pk)],
                "index": "0",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )

        assert response.status_code == 302
        new_crawl = Crawl.objects.exclude(id__in=existing_crawl_ids).get()
        assert new_crawl.status == Crawl.StatusChoices.QUEUED
        assert new_crawl.retry_at is not None
        assert new_crawl.urls.strip() == "https://example.com/path#section-1"

    def test_archive_now_completes_new_captures_without_mutating_original(self, client, admin_user, snapshot, recursive_test_site):
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_crawl

        snapshot.url = recursive_test_site["root_url"] + "#original-fragment"
        snapshot.status = "sealed"
        snapshot.retry_at = None
        snapshot.save()
        snapshot.output_dir.mkdir(parents=True, exist_ok=True)
        original_file = snapshot.output_dir / "original.txt"
        original_file.write_text("Keep this historical capture")
        snapshot.write_index_jsonl()
        original_row = Snapshot.objects.values().get(pk=snapshot.pk)
        original_index = (snapshot.output_dir / "index.jsonl").read_bytes()
        client.force_login(admin_user)

        # Each explicit action creates one new historical capture; restarting
        # that crawl must not duplicate it, mutate the original, or lose #frags.
        for expected_count in (2, 3):
            before = set(Crawl.objects.values_list("pk", flat=True))
            response = client.post(
                reverse("admin:core_snapshot_changelist"),
                {"action": "resnapshot_snapshot", "_selected_action": [str(snapshot.pk)], "index": "0"},
                HTTP_HOST=ADMIN_TEST_HOST,
            )
            assert response.status_code == 302
            new_crawl = Crawl.objects.exclude(pk__in=before).get()
            assert response.url == f"/admin/crawls/crawl/{new_crawl.pk}/change/#snapshots"
            for _ in range(2):
                run_crawl(str(new_crawl.pk), selected_plugins=["wget"], show_progress=False)
                assert Snapshot.objects.filter(url=snapshot.url).count() == expected_count
            captured = new_crawl.snapshot_set.get()
            assert captured.pk != snapshot.pk
            assert captured.status == "sealed"
            assert captured.timestamp != snapshot.timestamp
            result = captured.archiveresult_set.get(plugin="wget")
            assert result.status == "succeeded"
            assert result.output_size > 0
            saved_record = json.loads((captured.output_dir / "index.jsonl").read_text().splitlines()[0])
            assert saved_record["id"].replace("-", "") == str(captured.pk).replace("-", "")
            assert saved_record["url"] == snapshot.url
            assert Snapshot.objects.values().get(pk=snapshot.pk) == original_row
            assert original_file.read_text() == "Keep this historical capture"
            assert (snapshot.output_dir / "index.jsonl").read_bytes() == original_index

    def test_archive_now_action_groups_multiple_snapshots_into_one_crawl(self, client, admin_user, snapshot):
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot

        existing_crawl_ids = set(Crawl.objects.values_list("id", flat=True))
        other_snapshot = Snapshot.objects.create(
            url="https://example.com/other#frag",
            crawl=snapshot.crawl,
            status=Snapshot.StatusChoices.STARTED,
        )

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_changelist")
        response = client.post(
            url,
            {
                "action": "resnapshot_snapshot",
                "_selected_action": [str(snapshot.pk), str(other_snapshot.pk)],
                "index": "0",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )

        assert response.status_code == 302
        new_crawl = Crawl.objects.exclude(id__in=existing_crawl_ids).get()
        assert new_crawl.status == Crawl.StatusChoices.QUEUED
        assert set(new_crawl.urls.splitlines()) == {"https://example.com", "https://example.com/other#frag"}

    def test_change_view_archiveresults_inline_shows_process_and_machine_links(
        self,
        client,
        admin_user,
        snapshot,
        real_hash_projection,
    ):
        process, result = real_hash_projection
        machine = process.machine
        assert result.process_id == process.id

        client.force_login(admin_user)
        url = reverse("admin:core_snapshot_change", args=[snapshot.pk])
        response = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        assert b"Process" in response.content
        assert b"Machine" in response.content
        assert str(process.pid).encode() in response.content
        assert machine.hostname.encode() in response.content
        assert reverse("admin:machine_process_change", args=[process.id]).encode() in response.content
        assert reverse("admin:machine_machine_change", args=[machine.id]).encode() in response.content


def test_metadata_card_uses_dedicated_template_and_static_export_keeps_text(real_hash_projection):
    from django.template import Context

    from archivebox.core.templatetags.core_tags import plugin_card

    _process, result = real_hash_projection
    assert result.status == "succeeded"
    live = plugin_card(Context({}), result)
    assert "<iframe " in live
    assert f"_card/{result.id}" in live
    assert "data-compact" not in live
    assert "card=1" not in live
    assert "thumbnail-text-pre" not in live

    exported = plugin_card(Context({"STATIC_EXPORT": True, "STATIC_EXPORT_DIR": result.snapshot.output_dir}), result)
    assert "thumbnail-text-pre" in exported
    assert "&amp;card=1" not in exported


@pytest.mark.parametrize("in_place", [True, False])
def test_exported_hash_card_and_full_view_share_saved_data(real_hash_projection, browser_runtime, tmp_path, in_place):
    from django.core.management import call_command
    from playwright.sync_api import expect, sync_playwright

    _, result = real_hash_projection
    snapshot = result.snapshot
    output = result.embed_path()
    assert output
    original = (snapshot.output_dir / output).read_bytes()
    root_hash = json.loads(original)["root_hash"]
    # Rebuilding the collection index must leave the snapshot manifest alone.
    manifest = snapshot.output_dir / "index.jsonl"
    before = manifest.read_bytes() if manifest.exists() else None
    snapshot.write_html_details()
    assert (manifest.read_bytes() if manifest.exists() else None) == before
    destination = tmp_path / "offline archive"
    if in_place:
        snapshot.write_html_details()
        root = snapshot.output_dir
    else:
        call_command("site_export", query=f"id={snapshot.pk}", format="html", destination=str(destination))
        root = destination / snapshot.static_archive_path
    assert (root / output).read_bytes() == original
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]))
        page = browser.new_page(offline=True)
        index_card = None
        if in_place:
            page.goto((root / "index.html").as_uri())
        else:
            # Follow the real index link. A text fallback would conceal a
            # missing viewer and resolving its URL from the wrong directory.
            page.goto((destination / "index.html").as_uri())
            tile = page.locator('.snapshot-preview-cell iframe[title="Hashes card"]')
            index_card = tile.get_attribute("src")
            expect(tile.content_frame.locator("iframe").content_frame.locator(".tree code").first).to_have_attribute("title", root_hash)
            page.locator(".snapshot-preview-cell a").click()
            page.wait_for_url((root / "index.html").as_uri())
        card = page.locator('.thumb-card[data-plugin-name="hashes"]').first
        if not in_place:
            assert index_card and (destination / index_card).resolve() == (root / card.locator("iframe").get_attribute("src")).resolve()
        preview = card.get_attribute("data-preview-url")
        assert preview and preview.endswith("-full.html")
        assert card.locator("iframe").count() == 1
        thumbnail = card.locator("iframe").content_frame.locator("iframe").content_frame
        expect(thumbnail.locator(".tree code").first).to_have_attribute("title", root_hash)
        expect(thumbnail.locator("header")).to_be_hidden()
        page.goto((root / preview).as_uri())
        expect(page.locator(".tree code").first).to_have_attribute("title", root_hash)
        expect(page.locator("header")).to_be_visible()
        browser.close()


def test_metadata_raw_preview_bypasses_full_template(real_hash_projection, client):
    from archivebox.core.routes_util import get_snapshot_host

    _process, result = real_hash_projection
    snapshot = result.snapshot
    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    path = f"/{result.embed_path()}"
    host = get_snapshot_host(str(snapshot.id))
    raw_file = snapshot.output_dir / result.embed_path()

    full = client.get(path + "?preview=1", HTTP_HOST=host)
    assert full.status_code == 200
    assert b'aria-label="Output actions"' in full.content
    assert b'class="abx-output-icon abx-output-icon--hashes"' in full.content

    raw = client.get(path + "?preview=1&raw=1", HTTP_HOST=host)
    assert raw.status_code == 200
    assert b"archivebox-text-preview" in raw.content
    assert b'aria-label="Output actions"' not in raw.content
    assert json.loads(raw_file.read_text())["root_hash"].encode() in raw.content

    download = client.get(path, HTTP_HOST=host)
    assert download.status_code == 200
    assert b"".join(download.streaming_content) == raw_file.read_bytes()


def test_snapshot_grid_and_list_use_initial_when_only_responses_are_saved(client, admin_user, snapshot):
    from archivebox.core.models import ArchiveResult

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_files={"all/largest.png": {"size": 500, "mimetype": "image/png"}},
    )
    client.force_login(admin_user)
    for route in ("admin:grid", "admin:core_snapshot_changelist"):
        response = client.get(reverse(route), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        html = response.content.decode()
        assert f"_card/{result.id}" not in html
        assert "/preview/responses/" not in html
        assert re.search(r'class="snapshot-thumbnail-initial"[^>]*>E</span>', html)


def test_snapshot_thumbnail_selection_uses_plugin_declarations(snapshot):
    from archivebox.core.models import ArchiveResult
    from archivebox.plugins.output_groups import snapshot_thumbnail_result

    for plugin, files in (
        ("screenshot", {"screenshot.png": {"size": 1}}),
        ("seo", {"featured-image.jpg": {"size": 40}}),
        (
            "responses",
            {
                "all/tracker.png": {"size": 9999, "mimetype": "image/png", "width": 1, "height": 1},
                "all/banner.png": {"size": 500, "mimetype": "image/png", "width": 5000, "height": 20},
                "all/photo.png": {"size": 300, "mimetype": "image/png", "width": 1000, "height": 600},
                "all/legacy.png": {"size": 700, "mimetype": "image/png"},
                "all/broken.png": {"size": "invalid"},
                "all/no-info.png": None,
            },
        ),
        ("favicon", {"favicon.ico": {"size": 10}}),
    ):
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, status="failed", output_files=files)
    results = snapshot.archiveresult_set.all().order_by("id")
    selected = snapshot_thumbnail_result(results)

    assert selected is not None
    assert selected.plugin == "screenshot"


def test_archivewebpage_recording_metadata_is_text_not_snapshot(client, snapshot):
    from archivebox.core.routes_util import get_snapshot_host

    snapshot.permissions = "public"
    snapshot.save(update_fields=["permissions"])
    recording = snapshot.output_dir / "archivewebpage" / "recording.json"
    recording.parent.mkdir(parents=True, exist_ok=True)
    recording.write_text('{"collectionId": "recording-metadata"}')

    response = client.get(
        "/archivewebpage/recording.json?preview=1",
        HTTP_HOST=get_snapshot_host(str(snapshot.id)),
    )
    assert response.status_code == 200
    assert b"archivebox-text-preview" in response.content
    assert b"recording-metadata" in response.content
    assert b"navigator.serviceWorker.register" not in response.content

    wacz = snapshot.output_dir / "archivewebpage" / "archivewebpage.wacz"
    with zipfile.ZipFile(wacz, "w") as archive:
        archive.writestr(
            "pages/pages.jsonl",
            '{"format":"json-pages-1.0"}\n{"url":"https://example.com/"}\n',
        )

    response = client.get(
        "/archivewebpage/archivewebpage.wacz?preview=1",
        HTTP_HOST=get_snapshot_host(str(snapshot.id)),
    )
    assert response.status_code == 200
    assert b"navigator.serviceWorker.register" in response.content
    source = re.search(rb'data-source="([^"]+)"', response.content)
    assert source is not None
    assert urlsplit(source[1].decode()).path == "/archivewebpage/archivewebpage.wacz"


@pytest.fixture
def configured_snapshot_admin(live_server):
    from archivebox.machine.models import Machine

    machine = Machine.current()
    assert machine.config is not None
    machine.config.update(BASE_URL=live_server.url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    machine.save(update_fields=["config"])
    return live_server


def test_snapshot_change_form_saves_new_folder_on_mobile(configured_snapshot_admin, browser_runtime, admin_user, snapshot):
    from playwright.sync_api import expect, sync_playwright

    set_persona_cookies(snapshot.crawl, "example.com")
    origin = configured_snapshot_admin.url
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(origin + reverse("admin:core_snapshot_change", args=[snapshot.pk]))
        pills = page.locator("#id_tags_editor_pills .tag-pill")
        expect(pills).to_have_count(2)
        for index, name in enumerate(("alpha", "beta")):
            expect(pills.nth(index)).to_have_attribute("data-tag", name)
            expect(pills.nth(index)).to_have_text(f"{name}×")
        expect(page.locator(".admin-diagram")).to_contain_text(snapshot.domain)
        with page.expect_popup() as popup:
            page.locator("#add_id_folder").click()
        folder = popup.value
        folder.locator("#id_name").fill("Development")
        with folder.expect_response(lambda response: response.request.method == "POST") as saved:
            folder.locator('[name="_save"]').click()
        assert saved.value.status == 200
        expect(page.locator("#id_folder option:checked")).to_have_text("Development")

        page.set_viewport_size({"width": 390, "height": 844})
        page.get_by_role("button", name="Re-Archive").click()
        menu = page.locator(".admin-dropdown-menu")
        expect(menu).to_be_visible()
        box = menu.bounding_box()
        assert box and 0 <= box["x"] < box["x"] + box["width"] <= 390
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        page.locator("#id_title").fill("Development notes")
        expect(page.locator("#id_permissions_config")).to_have_count(0)
        page.get_by_role("button", name="Share", exact=True).click()
        share = page.get_by_role("dialog", name="Share")
        expect(share).to_contain_text(snapshot.title or snapshot.url)
        expect(share.get_by_label("Owner", exact=True)).to_be_visible()
        bounds = share.bounding_box()
        assert bounds and 0 <= bounds["x"] < bounds["x"] + bounds["width"] <= 390
        unlisted = share.get_by_role("menuitemradio", name="Unlisted")
        unlisted.click()
        share.locator("[data-share-save]").click()
        share.get_by_role("checkbox").check()
        share.get_by_role("button", name="Share anyway").click()
        expect(unlisted).to_be_checked()
        expect(share.get_by_label("Share URL")).to_be_visible()
        export = share.get_by_role("button", name="Export", exact=True)
        export.click(timeout=4000)
        formats = share.get_by_role("menu", name="Export snapshots")
        expect(formats.get_by_role("menuitem", name="All-in-one WACZ")).to_be_visible()
        bounds = formats.bounding_box()
        assert bounds and 0 <= bounds["x"] < bounds["x"] + bounds["width"] <= 390
        page.keyboard.press("Escape")
        expect(formats).to_be_hidden()
        expect(share).to_be_visible()
        export.click()
        with page.expect_download() as download:
            formats.get_by_role("menuitem", name="JSONL").click()
        assert [json.loads(line)["url"] for line in download.value.path().read_text().splitlines()] == [snapshot.url]
        expect(share).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/set-permissions/")) as changed:
            share.get_by_role("menuitemradio", name="Private").click()
            share.locator("[data-share-save]").click()
        assert changed.value.json()["permissions"] == "private"
        expect(share).to_have_count(0)
        page.locator('button[name="_continue"]').click()
        expect(page.locator(".messagelist")).to_contain_text("changed successfully")
        browser.close()
    snapshot.refresh_from_db()
    assert snapshot.folder.name == "Development"
    assert set(snapshot.tags.values_list("name", flat=True)) == {"alpha", "beta"}
    assert snapshot.title == "Development notes"
    assert snapshot.permissions == "private"


def test_snapshot_rows_on_mobile_tablet_and_desktop(configured_snapshot_admin, browser_runtime, admin_user, crawl, client):
    from datetime import timedelta
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.utils import timezone
    from playwright.sync_api import expect, sync_playwright
    from archivebox.api.auth import get_or_create_api_token
    from archivebox.core.models import Snapshot, Tag
    from archivebox.tests.conftest import api_auth_headers

    today = Snapshot.objects.create(
        url="https://www.example.com/today",
        title="Pokémon Legends: Z-A teased for 2025 release",
        crawl=crawl,
        status="sealed",
        permissions="public",
    )
    # Only a capture with recorded output can hide its sealed badge in compact mode.
    payload = b"<!DOCTYPE html><title>Saved snapshot</title><p>Archived content</p>"
    token = get_or_create_api_token(admin_user)
    assert token is not None
    uploaded = client.post(
        "/api/v1/core/archiveresults",
        {
            "snapshot_id": str(today.pk),
            "plugin": "chrome_extension_singlefile",
            "files": SimpleUploadedFile("singlefile.html", payload, content_type="text/html"),
        },
        **{**api_auth_headers(token.token, django_client=True), "HTTP_HOST": urlsplit(configured_snapshot_admin.url).netloc},
    )
    assert uploaded.status_code == 200, uploaded.content
    today.refresh_from_db()
    assert today.status == Snapshot.StatusChoices.SEALED and today.output_size == len(payload)
    assert (today.output_dir / "chrome_extension_singlefile" / "singlefile.html").read_bytes() == payload
    today.tags.set(
        [
            Tag.objects.get_or_create(name=name)[0]
            for name in (
                "research",
                "long-term-reference",
                "software-engineering-and-infrastructure",
                "read-and-discuss-with-the-team",
                "saved-for-later",
            )
        ],
    )
    older = Snapshot.objects.create(
        url="https://example.com/older",
        title="Older snapshot",
        crawl=crawl,
        status="queued",
        permissions="private",
    )
    Snapshot.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=2))
    untouched = Snapshot.objects.create(
        url="https://example.com/never-captured",
        title="Untouched snapshot",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    assert untouched.downloaded_at is None and not untouched.archiveresult_set.exists()
    Snapshot.objects.filter(pk=untouched.pk).update(created_at=timezone.now() - timedelta(days=3))
    untouched.tags.add(Tag.objects.get_or_create(name="saved-for-later")[0])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{configured_snapshot_admin.url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(f"{configured_snapshot_admin.url}/admin/core/snapshot/")
        for width, height in (
            (320, 900),
            (390, 900),
            (700, 900),
            (844, 390),
            (932, 430),
            (701, 600),
            (744, 1133),
            (820, 1180),
            (834, 1194),
            (1024, 1366),
            (800, 600),
            (940, 700),
            (1000, 900),
            (1001, 900),
            (1024, 768),
            (1133, 744),
            (1280, 900),
            (1331, 894),
            (1920, 900),
        ):
            page.set_viewport_size({"width": width, "height": height})
            # A desktop viewport can contain a narrower embedded results area.
            page.locator("#changelist-form > .results").evaluate(
                "(node, width) => node.style.maxWidth = width === 1331 ? '752px' : ''",
                width,
            )
            today_row = page.locator("#result_list tbody tr").filter(has_text="Pokémon Legends: Z-A")
            older_row = page.locator("#result_list tbody tr").filter(has_text="Older snapshot")
            # Chromium delivers the media query change after the viewport resize command returns.
            expect(today_row).to_have_attribute("draggable", "true" if width > 767 else "false")
            if width <= 767:
                page.locator(".snapshot-mobile-mode").click()
                page.locator('#library-mode-menu [data-sidebar-mode-link="folders"]').click()
                sidebar_toggle = page.locator(".folder-mobile-toggle")
                assert sidebar_toggle.get_attribute("aria-expanded") == "true"
                assert page.locator("#folder-sidebar #folder-search").is_visible()
                sidebar_toggle.click()
                assert not sidebar_toggle.is_visible()
                assert page.locator(".snapshot-mobile-mode").is_visible()
                assert not page.locator(".snapshot-view-icon-toggle").is_visible()
                assert not page.locator(".filter-pane-toggle").is_visible()
            elif width <= 1024:
                sidebar_toggle = page.locator(".folder-mobile-toggle")
                for expanded in (True, False):
                    sidebar_toggle.click()
                    assert sidebar_toggle.get_attribute("aria-expanded") == str(expanded).lower()
                    heading = page.locator(".folder-section-heading").bounding_box()
                    for selector in (".snapshot-view-icon-toggle", ".filter-pane-toggle"):
                        button = page.locator(selector).bounding_box()
                        assert button is not None
                        assert heading is not None
                        assert heading["y"] <= button["y"]
                        assert button["y"] + button["height"] <= heading["y"] + heading["height"]
            original_url = today_row.locator(".snapshot-original-url")
            assert original_url.inner_text() == "example.com/today"
            assert original_url.get_attribute("href") == "https://www.example.com/today"
            page.evaluate("document.fonts.ready")
            assert today_row.locator(".field-title_str b").evaluate("(node) => getComputedStyle(node).fontFamily").startswith('"Open Sans"')
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            results = page.locator("#changelist-form > .results")
            compact = (
                require(results.bounding_box())["width"] <= 900 or (height >= width and width <= 1024) or (width <= 939 and height <= 500)
            )
            if compact:
                assert results.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            assert page.locator("#result_list thead").is_visible() != compact
            if not compact:
                assert today_row.evaluate("(row) => getComputedStyle(row).display") == "table-row"
                for row in (today_row, older_row):
                    for field in (
                        "files",
                        "size_with_stats",
                        "created_at_display",
                        "permissions_badge",
                        "status_with_progress",
                        "preview_icon",
                    ):
                        assert row.locator(f".field-{field}").is_visible()
                    assert row.locator(".snapshot-created-at__date").is_visible()
                    assert row.locator(".snapshot-created-at__time").is_visible()
                    assert not row.locator(".snapshot-created-at__relative").is_visible()
                    assert not row.locator(".snapshot-row-permission").is_visible()
                    # Opening the sidebar moves the whole table. Sample all
                    # edges in one frame so adjacent cells share an origin.
                    boxes = row.locator("td:visible").evaluate_all(
                        "cells => cells.map(cell => cell.getBoundingClientRect().toJSON())",
                    )
                    assert len(boxes) >= 2
                    assert all(a["right"] <= b["left"] + 1 for a, b in zip(boxes, boxes[1:])), (width, boxes)
                today_row.locator(".action-select").check()
                assert today_row.locator(".action-select").is_checked()
                today_row.locator(".action-select").uncheck()
                continue
            assert today_row.locator(".snapshot-created-at__relative").is_visible()
            assert not today_row.locator(".snapshot-created-at__date").is_visible()
            assert not older_row.locator(".snapshot-created-at__time").is_visible()
            assert not today_row.locator(".snapshot-status-sealed").is_visible()
            assert older_row.locator(".field-status_with_progress").is_visible()
            assert not today_row.locator(".field-files").is_visible()
            assert today_row.locator(".field-preview_icon").is_visible()
            assert today_row.locator(".snapshot-row-permission").is_visible()
            assert older_row.locator(".snapshot-row-permission").is_visible()
            assert today_row.locator(".action-select").is_visible()
            assert require(today_row.bounding_box())["height"] < 100
            short_title = older_row.locator(".field-title_str > a:not(.snapshot-title-detail-hitbox)").bounding_box()
            short_url = older_row.locator(".snapshot-title-url").bounding_box()
            assert short_title is not None
            assert short_title["height"] < 22
            assert short_url is not None
            assert 0 <= short_url["y"] - (short_title["y"] + short_title["height"]) <= 6
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            title_box = today_row.locator(".field-title_str > a:not(.snapshot-title-detail-hitbox)").bounding_box()
            date_box = today_row.locator(".field-created_at_display").bounding_box()
            url_box = today_row.locator(".snapshot-title-url").bounding_box()
            checkbox_box = today_row.locator(".action-select").bounding_box()
            assert checkbox_box is not None
            assert url_box is not None
            assert abs((checkbox_box["y"] + checkbox_box["height"] / 2) - (url_box["y"] + url_box["height"] / 2)) < 0.5
            tags_box = today_row.locator(".field-tags_inline").bounding_box()
            assert tags_box is not None
            assert title_box is not None
            assert title_box["y"] < url_box["y"] < tags_box["y"]
            assert date_box is not None
            assert abs((tags_box["y"] + tags_box["height"] / 2) - (date_box["y"] + date_box["height"] / 2)) < 2
            older_date = older_row.locator(".snapshot-created-at__date").bounding_box()
            permission = older_row.locator(".snapshot-row-permission").bounding_box()
            assert older_date is not None
            assert permission is not None
            assert abs((older_date["y"] + older_date["height"] / 2) - (permission["y"] + permission["height"] / 2)) < 2
            assert max(abs(title_box["x"] - box["x"]) for box in (url_box, tags_box)) < 2
            preview_box = today_row.locator(".field-preview_icon").bounding_box()
            assert preview_box is not None
            assert preview_box["x"] > title_box["x"]
            assert abs((preview_box["x"] + preview_box["width"] / 2) - (date_box["x"] + date_box["width"] / 2)) < 2
            permission_box = today_row.locator(".snapshot-row-permission").bounding_box()
            relative_date = today_row.locator(".snapshot-created-at__relative").bounding_box()
            assert permission_box is not None
            assert relative_date is not None
            assert relative_date["x"] - (permission_box["x"] + permission_box["width"]) == pytest.approx(4, abs=0.5)
            assert older_date["x"] - (permission["x"] + permission["width"]) == pytest.approx(4, abs=0.5)
            tag_editor = today_row.locator(".tag-editor-inline").bounding_box()
            assert tag_editor is not None
            assert abs(tag_editor["x"] - title_box["x"]) < 2
            if width == 390:
                checkbox = today_row.locator(".action-select").bounding_box()
                assert date_box["x"] > title_box["x"]
                assert checkbox is not None
                assert checkbox["x"] >= require(today_row.bounding_box())["x"]
            toggle = today_row.locator(".library-tags-toggle")
            assert 0 < today_row.locator(".tag-pill:visible").count() <= 5
            if toggle.is_visible():
                assert today_row.locator(".tag-pill:visible").count() < 5
                toggle.click()
                assert today_row.locator(".tag-pill:visible").count() == 5
                toggle.click()
                assert 0 < today_row.locator(".tag-pill:visible").count() < 5
            else:
                assert today_row.locator(".tag-pill:visible").count() == 5
            summary = page.locator(".actions-top .action-summary")
            summary_top = require(summary.bounding_box())["y"]
            today_row.locator(".action-select").check()
            assert today_row.locator(".action-select").is_checked()
            # Revealing actions must not move the counts vertically.
            assert require(summary.bounding_box())["y"] == pytest.approx(summary_top, abs=1)
            toolbar = page.locator("#toolbar").bounding_box()
            if width <= 767:
                assert toolbar is not None
                assert require(summary.bounding_box())["x"] + require(summary.bounding_box())["width"] <= toolbar["x"] + 1
            else:
                assert toolbar is not None
                assert require(summary.bounding_box())["x"] >= toolbar["x"] + toolbar["width"] - 1
            tag_toggle = page.locator(".actions-top .action-tags-toggle")
            if width <= 767:
                assert tag_toggle.is_visible()
                assert not page.locator(".actions-top .actions-tags-with-buttons").is_visible()
                buttons = page.locator(".actions-top .action-buttons > *").all()
                assert len(buttons) == 5
                tops = [require(button.bounding_box())["y"] for button in buttons]
                assert max(tops) - min(tops) < 1
                # More than three actions stay together below search on mobile.
                assert tops[0] == pytest.approx(toolbar["y"] + 37, abs=1)
                assert toolbar["width"] >= 148
                for button in page.locator(".actions-top .action-buttons .button").all():
                    assert require(button.bounding_box())["height"] == pytest.approx(36, abs=1)
                tag_toggle.click()
                assert page.locator(".actions-top .actions-tags-with-buttons").is_visible()
            else:
                assert tag_toggle.is_visible()
                assert not page.locator(".actions-top .actions-tags-with-buttons").is_visible()
                assert abs(require(tag_toggle.bounding_box())["y"] - toolbar["y"]) < 8
            tag_input = today_row.locator(".tag-inline-input-sm")
            tag_input.focus()
            assert today_row.locator(".tag-remove-btn").first.is_visible()
            tag_input.blur()
            today_row.locator(".action-select").uncheck()
            today_row.locator(".action-select").blur()

        # Verify the tablet table is interactive, not merely styled as a table.
        # Follow the real admin sort links and assert the returned row order.
        for width, height in ((1440, 900), (1600, 900)):
            page.set_viewport_size({"width": width, "height": height})
            rows = page.locator("#result_list tbody tr .action-select")
            for column, ascending in (
                ("title_str", [str(older.pk), str(today.pk), str(untouched.pk)]),
                ("created_at_display", [str(untouched.pk), str(older.pk), str(today.pk)]),
                ("tags_inline", [str(older.pk), str(untouched.pk), str(today.pk)]),
            ):
                page.goto(f"{configured_snapshot_admin.url}/admin/core/snapshot/")
                header = page.locator(f"#result_list thead th.column-{column}")
                link = header.locator(".text a")
                directions = set()
                for _ in range(2):
                    with page.expect_navigation(wait_until="domcontentloaded"):
                        link.click()
                    direction = "ascending" if "ascending" in require(header.get_attribute("class")).split() else "descending"
                    assert direction in require(header.get_attribute("class")).split()
                    directions.add(direction)
                    assert rows.evaluate_all("(inputs) => inputs.map((input) => input.value)") == (
                        ascending if direction == "ascending" else ascending[::-1]
                    )
                assert directions == {"ascending", "descending"}

        page.set_viewport_size({"width": 320, "height": 900})
        page.goto(f"{configured_snapshot_admin.url}/admin/core/snapshot/")
        untouched_badge = page.locator("#result_list tbody tr").filter(has_text="Untouched snapshot").locator(".snapshot-status-sealed")
        expect(untouched_badge).to_be_visible()
        expect(untouched_badge).to_have_text("No capture")
        expect(untouched_badge).to_have_attribute("title", "SEALED: No capture was recorded for this snapshot.")
        expect(
            page.locator("#result_list tbody tr").filter(has_text="Pokémon Legends: Z-A").locator(".snapshot-status-sealed"),
        ).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()


def test_compact_snapshot_grid_and_svg_permissions(live_server, browser_runtime, admin_user, crawl, settings):
    from datetime import timedelta
    from django.utils import timezone
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Snapshot, Tag
    from archivebox.config.common import get_config

    title = "A long snapshot title that remains readable without pushing the URL and tags out of alignment"
    today = Snapshot.objects.create(
        url="https://www.example.com/grid",
        title=title,
        crawl=crawl,
        status="sealed",
        config={"PERMISSIONS": "unlisted"},
    )
    now = timezone.localtime()
    age_minutes = min(5, now.hour * 60 + now.minute)
    relative_date = f"{age_minutes}m ago" if age_minutes else "just now"
    Snapshot.objects.filter(pk=today.pk).update(created_at=now - timedelta(minutes=age_minutes))
    today.tags.set(
        [
            Tag.objects.get_or_create(name=name)[0]
            for name in (
                "daily",
                "news",
                "long-term-reference",
                "software-engineering-and-infrastructure",
                "read-and-discuss-with-the-team",
                "distributed-systems",
            )
        ],
    )
    older = Snapshot.objects.create(
        url="https://example.com/older",
        title="Short title",
        crawl=crawl,
        status="queued",
        config={"PERMISSIONS": "private"},
    )
    older.tags.set([Tag.objects.get_or_create(name="reading-list")[0]])
    old_date = timezone.now() - timedelta(days=2)
    Snapshot.objects.filter(pk=older.pk).update(created_at=old_date)
    admin_url = live_server.url
    settings.CONFIG = get_config(overrides={"BASE_URL": admin_url, "SERVER_SECURITY_MODE": "safe-onedomain-nojsreplay"})
    set_machine_config(BASE_URL=admin_url, SERVER_SECURITY_MODE="safe-onedomain-nojsreplay")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(has_touch=True)
        page.on("dialog", lambda dialog: dialog.dismiss())
        page.goto(f"{admin_url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(f"{admin_url}{reverse('admin:grid')}")
        for width in (320, 390, 800, 1280, 1920):
            page.set_viewport_size({"width": width, "height": 1000})
            page.evaluate("document.fonts.ready")
            card = page.locator(".cards .card").filter(has_text=title)
            old_card = page.locator(".cards .card").filter(has_text="Short title")
            expect(card).to_have_attribute("draggable", "true" if width > 767 else "false")
            assert card.locator(".card-date").inner_text() == relative_date
            assert old_card.locator(".card-date").inner_text() == timezone.localtime(old_date).strftime("%Y-%m-%d")
            assert card.locator(".card-url").inner_text() == "example.com/grid"
            assert card.locator(".card-url").get_attribute("href") == today.url
            assert card.locator(".snapshot-row-permission").get_attribute("aria-label") == "Unlisted"
            assert card.locator(".snapshot-row-permission svg").is_visible()
            assert not card.locator(".snapshot-status-sealed").is_visible()
            assert old_card.locator(".card-status").is_visible()
            assert require(card.locator(".card-info").bounding_box())["height"] < 45
            assert (
                require(card.locator(".card-media").bounding_box())["height"]
                > 2 * require(card.locator(".card-info").bounding_box())["height"]
            )
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            title_box = card.locator(".card-title").bounding_box()
            url_box = card.locator(".card-url").bounding_box()
            tags_box = card.locator(".card-tags").bounding_box()
            preview_box = card.locator(".card-media").bounding_box()
            date_box = card.locator(".card-date").bounding_box()
            url_text_box = card.locator(".card-url code").bounding_box()
            assert title_box is not None
            assert url_text_box is not None
            assert abs(title_box["x"] + 6 - url_text_box["x"]) < 1
            assert date_box is not None
            assert tags_box is not None
            assert abs(date_box["y"] + date_box["height"] / 2 - tags_box["y"] - tags_box["height"] / 2) < 1
            assert abs(date_box["x"] + date_box["width"] - tags_box["x"] - tags_box["width"] + 5) < 1
            assert (
                require(card.locator(".tags-inline-editor").bounding_box())["x"]
                + require(card.locator(".tags-inline-editor").bounding_box())["width"]
                <= date_box["x"] - 6
            )
            assert preview_box is not None
            assert abs(tags_box["y"] + tags_box["height"] - preview_box["y"] - preview_box["height"]) < 1
            assert url_box is not None
            assert title_box["y"] < url_box["y"] < preview_box["y"] < tags_box["y"]
            assert 0 <= url_box["y"] - title_box["y"] - title_box["height"] <= 6
            assert old_card.locator('.tag-pill[data-tag="reading-list"]').is_visible()
            assert 0 < card.locator(".tag-pill:visible").count() < 6
            tag_boxes = [tag.bounding_box() for tag in card.locator(".tag-pill:visible").all()]
            assert max(require(box)["y"] for box in tag_boxes) - min(require(box)["y"] for box in tag_boxes) < 1
            for selector in (".library-tags-toggle", ".tag-inline-input-sm", ".snapshot-row-permission", ".card-date"):
                control = card.locator(selector)
                box = control.bounding_box()
                assert box is not None
                assert abs(box["y"] + box["height"] / 2 - require(tag_boxes[0])["y"] - require(tag_boxes[0])["height"] / 2) < 1, (
                    width,
                    selector,
                    control.evaluate(
                        "el => {const s=getComputedStyle(el);return {margin:s.margin,padding:s.padding,lineHeight:s.lineHeight,alignSelf:s.alignSelf,transform:s.transform}}",
                    ),
                )
            card.locator(".library-tags-toggle").click()
            assert card.locator(".tag-pill:visible").count() == 6
            card.locator(".library-tags-toggle").click()
            card.locator(".action-select").check()
            assert "selected-card" in require(card.get_attribute("class"))
            card.locator(".action-select").uncheck()
            card.locator(".tag-inline-input-sm").focus()
            assert card.locator(".tag-remove-btn").first.is_visible()
            card.locator(".tag-inline-input-sm").blur()
        page.set_viewport_size({"width": 390, "height": 900})
        card = page.locator(".cards .card").filter(has_text=title)
        tag_input = card.locator(".tag-inline-input-sm")
        tag_input.tap()
        assert tag_input.evaluate("el => el === document.activeElement")
        expect(tag_input).to_have_css("width", "120px")
        tag_input.fill("mobile-added-tag")
        with page.expect_response(lambda response: "tags/add-to-snapshot/" in response.url and response.request.method == "POST") as added:
            tag_input.press("Enter")
        assert added.value.ok
        card.locator('.tag-pill[data-tag="mobile-added-tag"]').wait_for(state="visible")
        page.reload()
        assert page.locator(".card").filter(has_text=title).locator('.tag-pill[data-tag="mobile-added-tag"]').count() == 1
        page.set_viewport_size({"width": 1920, "height": 1000})
        page.goto(f"{admin_url}/admin/core/snapshot/")
        row = page.locator("#result_list tbody tr").filter(has_text=title)
        button = row.locator(".snapshot-permissions-button")
        assert button.locator("svg").is_visible()
        assert require(button.locator("svg").bounding_box())["width"] == 18
        assert button.locator(".snapshot-permissions-icon").evaluate("(node) => getComputedStyle(node).color") == "rgb(148, 163, 184)"
        expect(page.locator("template[data-snapshot-permissions-menu]")).to_have_count(1)
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        button.press("Enter")
        expect(row.locator(".abx-share-heading")).to_have_text(f"Share: {title}")
        selected_permission = row.get_by_role("menuitemradio", name="Unlisted")
        expect(selected_permission).to_be_focused()
        expect(selected_permission).to_have_attribute("aria-checked", "true")
        selected_permission.press("Escape")
        expect(button).to_be_focused()
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        button.press("Enter")
        selected_permission.press("ArrowUp")
        public_permission = row.get_by_role("menuitemradio", name="Public")
        expect(public_permission).to_be_focused()
        public_permission.press("ArrowDown")
        selected_permission.press("ArrowDown")
        private_permission = row.get_by_role("menuitemradio", name="Private")
        expect(private_permission).to_be_focused()
        with page.expect_response(lambda response: "set-permissions" in response.url and response.request.method == "POST") as saved:
            private_permission.press("Enter")
            row.locator("[data-share-save]").click()
        assert saved.value.ok, (saved.value.status, saved.value.headers)
        page.wait_for_function("document.querySelectorAll('.snapshot-permissions-quick[data-current-permissions=private]').length === 2")
        expect(button).to_be_focused()
        expect(page.locator(".snapshot-permissions-menu")).to_have_count(0)
        assert button.locator("svg").is_visible()
        page.set_viewport_size({"width": 390, "height": 900})
        assert row.locator(".snapshot-row-permission").get_attribute("aria-label") == "Private"
        page.set_viewport_size({"width": 1920, "height": 1000})
        page.goto(admin_url + reverse("admin:crawls_crawl_change", args=[crawl.pk]))
        panel = page.locator(".snapshot-changelist-widget")
        expect(panel.locator("template[data-snapshot-permissions-menu]")).to_have_count(1)
        row = panel.locator("#result_list tbody tr").filter(has_text=title)
        row.locator(".snapshot-permissions-button").click()
        expect(row.locator(".abx-share-heading")).to_have_text(f"Share: {title}")
        expect(row.get_by_role("menuitemradio", name="Private")).to_have_attribute("aria-checked", "true")
        browser.close()
    today.refresh_from_db()
    assert today.permissions == "private"
    assert today.tags.filter(name="mobile-added-tag").exists()


@pytest.mark.parametrize("status", ["queued", "deleting"])
def test_compact_rows_keep_untitled_capture_readable(configured_snapshot_admin, browser_runtime, admin_user, crawl, status):
    from playwright.sync_api import sync_playwright
    from archivebox.core.models import Snapshot

    snapshot = Snapshot.objects.create(
        url="https://www.iana.org/domains/idn-tables/tables/youtube_telu_1.0.txt",
        title="",
        crawl=crawl,
        status=status,
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{configured_snapshot_admin.url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(f"{configured_snapshot_admin.url}/admin/core/snapshot/")
        row = page.locator("#result_list tbody tr").filter(has=page.locator(f'input[value="{snapshot.pk}"]'))
        for width in (320, 390, 700):
            page.set_viewport_size({"width": width, "height": 900})
            title = row.locator(".snapshot-title-fallback")
            assert title.is_visible()
            assert title.inner_text() == "youtube_telu_1.0.txt"
            assert require(title.get_attribute("href")).endswith(f"/{snapshot.archive_path_from_db}")
            date = row.locator(".field-created_at_display").bounding_box()
            status = row.locator(".field-status_with_progress").bounding_box()
            assert date is not None
            assert status is not None
            assert abs(date["y"] + date["height"] / 2 - status["y"] - status["height"] / 2) < 2
            assert date["x"] + date["width"] <= status["x"]
            assert require(row.bounding_box())["height"] < 85
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            row.locator(".action-select").check()
            assert row.locator(".action-select").is_checked()
            row.locator(".action-select").uncheck()
        browser.close()


@pytest.mark.parametrize("title", [None, "", "Pending...", "https://www.iana.org/domains/idn-tables/tables/youtube_telu_1.0.txt"])
def test_snapshot_list_has_meaningful_untitled_link(admin_client, snapshot, title):
    snapshot.url = "https://www.iana.org/domains/idn-tables/tables/youtube_telu_1.0.txt"
    snapshot.title = title
    snapshot.save(update_fields=["url", "title"])
    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'class="snapshot-title-fallback"' in html
    assert ">youtube_telu_1.0.txt</b></a>" in html


@pytest.mark.parametrize("url", ["https://[broken", "https://[broken/<script>alert(1)</script>"])
def test_snapshot_list_legacy_malformed_url_fallback_is_escaped(admin_client, snapshot, url):
    from html import escape
    from archivebox.core.models import Snapshot

    # Preserve a real corrupt legacy row, bypassing only model normalization on write.
    Snapshot.objects.filter(pk=snapshot.pk).update(url=url, title="")
    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'class="snapshot-title-fallback"' in html
    assert f">{escape(url)}</b></a>" in html
    assert "<script>alert(1)</script>" not in html


def test_deleting_list_row_uses_only_status_cell(admin_client, snapshot):
    from archivebox.core.models import Snapshot

    Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.DELETING_STATE)
    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'class="snapshot-status-deleting"' in html
    assert "snapshot-delete-status" not in html
    assert "verifying file removal" not in html


def test_snapshot_folder_action_is_one_native_button_menu(admin_client, snapshot):
    from archivebox.core.models import Folder

    folder = Folder.objects.create(name="Research")
    response = admin_client.get(reverse("admin:core_snapshot_changelist"), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'class="actions-folder"' not in html
    assert html.count('name="folder_destination"') == 1
    assert 'class="action-folder-select" aria-label="Move to folder"' in html
    assert 'data-picker="/api/v1/core/folders/autocomplete/" data-picker-label="Find a folder" data-picker-destination="true"' in html
    # The native menu searches the bounded picker API instead of embedding
    # every collection folder into each snapshot list response.
    assert f'value="{folder.pk}"' not in html
    choices = admin_client.get(
        "/api/v1/core/folders/autocomplete/",
        {"q": "Research", "destination": "true"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert choices.status_code == 200
    assert choices.json()["choices"] == [{"id": str(folder.pk), "name": "Research"}]


@pytest.mark.parametrize("per_page", [2, 1])
def test_album_selection_submits_only_the_selected_snapshot(configured_snapshot_admin, browser_runtime, admin_user, crawl, per_page):
    import wave

    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.plugins.discovery import get_snapshot_list_views
    from archivebox.tests.conftest import set_machine_config

    # The same track appears both in an album capture and as a separate
    # snapshot. Grouping them visually must never change action ownership.
    snapshots = []
    for path, tracks in (("album/aerial-drift", ("Wanderer", "Lifted")), ("track/lifted-3", ("Lifted",))):
        snapshot = Snapshot.objects.create(crawl=crawl, url=f"https://lofigirl.bandcamp.com/{path}", title="Aerial drift")
        snapshots.append(snapshot)
        output = snapshot.output_dir / "ytdlp"
        output.mkdir(parents=True)
        for title in tracks:
            with wave.open(str(output / f"{title}.wav"), "wb") as audio:
                audio.setparams((1, 2, 44100, 0, "NONE", "not compressed"))
                audio.writeframes(bytes(176400))
            (output / f"{title}.info.json").write_text(json.dumps({"album": "Aerial drift", "artist": "MEGAS", "track": title}))
        files = {file.name: {"size": file.stat().st_size} for file in output.iterdir()}
        ArchiveResult.objects.create(snapshot=snapshot, plugin="ytdlp", status="succeeded", output_files=files)

    set_machine_config(SNAPSHOTS_PER_PAGE=per_page)
    origin = configured_snapshot_admin.url
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        modes = {"musiclist"} if per_page == 1 else {"grid", "musiclist"}
        for mode in get_snapshot_list_views().keys() & modes:
            route = reverse("admin:grid") if mode == "grid" else reverse("admin:core_snapshot_changelist") + f"?viewer={mode}"
            if per_page == 1:
                # The two captures must join the same album across a real
                # page boundary, with one action input per snapshot.
                with page.expect_response(lambda response: parse_qs(urlsplit(response.url).query).get("p") == ["2"]) as second:
                    page.goto(origin + route + "&q=filetype%3Amusic")
                    # Pagination starts listening for scroll after the search stream settles.
                    expect(page.locator(".changelist-footer.infinite-scroll")).to_be_attached()
                    page.locator(".music-tracks .music-row").first.hover()
                    page.mouse.wheel(0, 240)
                    expect(page.locator(".music-tracks .music-row")).to_have_count(3)
                assert second.value.ok
                expect(page.locator(".queryset-pagination")).to_be_hidden()
                expect(page.locator(".action-page-select")).to_have_text("2")
                assert "p" not in parse_qs(urlsplit(page.url).query)
            else:
                page.goto(origin + route)
            if mode == "musiclist":
                expect(page.locator(".music-album")).to_have_count(1)
                expect(page.locator(".music-cover strong")).to_have_text("Aerial drift")
                expect(page.locator(".music-cover small")).to_have_text("MEGAS")
                boxes = page.locator(".music-tracks input[type=checkbox]")
                expect(boxes).to_have_count(3)
                page.locator(".music-tracks .music-row").filter(has_text="Wanderer").locator("input").check()
            else:
                boxes = page.locator(".card input.action-select")
                page.locator(f'input.action-select[value="{snapshots[0].pk}"]').check()
            checked = boxes.and_(page.locator(":checked"))
            expect(checked).to_have_count(2 if mode == "musiclist" else 1)
            expect(page.locator(".action-selected-current")).to_have_text("1")
            expect(page.locator(".action-buttons")).to_be_visible()
            posted = page.locator("#changelist-form").evaluate("form => new FormData(form).getAll('_selected_action')")
            assert posted == [str(snapshots[0].pk)]
            checked.first.uncheck()
            expect(checked).to_have_count(0)
            expect(page.locator(".action-buttons")).to_be_hidden()
        browser.close()


@pytest.mark.parametrize("grid", [False, True])
def test_mobile_selection_menu_preserves_django_scope(configured_snapshot_admin, browser_runtime, admin_user, crawl, grid):
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Snapshot

    for number in range(53):
        Snapshot.objects.create(url=f"https://news.ycombinator.com/item?id={number}", title="Selection scope", crawl=crawl)
    Snapshot.objects.create(url="https://news.ycombinator.com/", title="Outside scope", crawl=crawl)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{configured_snapshot_admin.url}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        route = reverse("admin:grid") if grid else reverse("admin:core_snapshot_changelist")
        page.goto(f"{configured_snapshot_admin.url}{route}?q=title:Selection&o=-1&sidebar_sort=name")
        summary = page.locator(".action-summary")
        # Selection scope does not depend on whether the first page can report
        # an exact count or only the lookahead until the full count is available.
        exact, cached, display_count = summary.evaluate(
            "(summary) => [summary.dataset.countExact, summary.dataset.countCached, summary.dataset.displayCount]",
        )
        assert (exact, cached, display_count) in {
            ("true", "false", "53"),
            ("false", "true", "53"),
            ("false", "false", "51"),
        }
        count = page.locator(".snapshot-count-toggle")
        menu = page.locator("#snapshot-count-menu")
        boxes = page.locator("#changelist-form input.action-select")
        expect(boxes).to_have_count(50)
        # The deferred count can replace the lookahead between clicks. Verify
        # the actual filtered total before comparing selection labels against it.
        expect(summary).to_have_attribute("data-display-count", "53")
        display_count = "53"
        expect(count).to_have_text(display_count)
        expect(page.locator(".action-buttons")).not_to_be_visible()
        count.click()
        expect(menu.locator('[data-selection="none"]')).not_to_be_visible()
        menu.locator('[data-selection="matches"]').click()
        expect(count).to_have_class(re.compile(r"all-selected"))
        assert page.locator("input.select-across").input_value() == "1"
        assert boxes.evaluate_all("(boxes) => boxes.every(box => box.checked)")
        # A page-only selection after select-across must never submit all matches.
        count.click()
        menu.locator('[data-selection="page"]').click()
        expect(count).to_have_text(f"50/{display_count}")
        assert page.locator("input.select-across").input_value() == "0"
        posted = page.locator("#changelist-form").evaluate("(form) => [...new FormData(form).entries()]")
        assert len([value for key, value in posted if key == "_selected_action"]) == 50
        assert ["select_across", "0"] in posted
        count.click()
        menu.locator('[data-selection="none"]').click()
        expect(count).to_have_text(display_count)
        assert boxes.evaluate_all("(boxes) => boxes.every(box => !box.checked)")
        boxes.nth(0).check()
        boxes.nth(1).check()
        expect(count).to_have_text(f"2/{display_count}")
        expect(page.locator(".action-buttons")).to_be_visible()
        page.locator(".action-tags-toggle").click()
        expect(page.locator(".actions-tags-with-buttons")).to_be_visible()
        count.click()
        menu.locator('[data-selection="none"]').click()
        expect(page.locator(".actions-tags-with-buttons")).not_to_be_visible()
        count.click()
        menu.locator('[data-selection="filters"]').click()
        expect(page.locator("#changelist-filter")).to_be_visible()
        count.click()
        menu.locator('[data-selection="reset"]').click()
        expect(page).to_have_url(f"{configured_snapshot_admin.url}{route}?o=-1&sidebar_sort=name")
        expect(page.locator(".action-summary")).to_have_attribute("data-page-count", "50")
        # The server renders data-page-count before the deferred changelist
        # script installs the selection handlers on the new document.
        expect(page.locator(".action-summary")).to_have_attribute("data-summary-ready", "1")
        # Use the shipped function in Chrome with the server filter's exact
        # boundary cases, including rounding up from thousands to millions.
        assert page.evaluate("counts => counts.map(window.djangoAdminChangeList.compactCount)", [value for value, _ in MOBILE_COUNTS]) == [
            label for _, label in MOBILE_COUNTS
        ]
        browser.close()


MOBILE_COUNTS = [
    (0, "0"),
    (999, "999"),
    (1000, "1k"),
    (1001, "1.1k"),
    (9200, "9.2k"),
    (9999, "10k"),
    (10000, "10k"),
    (45598, "46k"),
    (240000, "240k"),
    (999000, "999k"),
    (999500, "1M"),
    (1000000, "1M"),
    (1050000, "1.1M"),
    (9800000, "9.8M"),
]


def test_mobile_view_only_staff_keep_filters(configured_snapshot_admin, browser_runtime, django_user_model, crawl):
    from django.contrib.auth.models import Permission
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Snapshot

    viewer = django_user_model.objects.create_user(username="mobile-viewer", password="testpassword", is_staff=True)
    viewer.user_permissions.add(Permission.objects.get(codename="view_snapshot", content_type__app_label="core"))
    Snapshot.objects.create(url="https://news.ycombinator.com/", title="Hacker News", crawl=crawl, permissions="public")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(f"{configured_snapshot_admin.url}/admin/login/")
        page.locator("#id_username").fill(viewer.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.goto(f"{configured_snapshot_admin.url}/admin/core/snapshot/")
        page.locator(".snapshot-count-toggle").click()
        expect(page.locator(".action-summary .action-counter")).to_have_attribute("data-actions-icnt", "1")
        expect(page.locator(".action-summary .action-match-count-static")).to_have_text("1")
        expect(page.locator("#snapshot-count-menu [data-selection=matches]")).to_have_count(0)
        expect(page.locator("#changelist-form select[name=action]")).to_have_count(0)
        page.get_by_role("menuitem", name="Advanced filters…").click()
        expect(page.locator("#changelist-filter")).to_be_visible()
        expect(page.locator(".snapshot-mobile-mode")).to_be_visible()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_change_form_sharing(configured_snapshot_admin, browser_runtime, admin_user, crawl, snapshot):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import ArchiveResult, Folder, Tag
    from archivebox.crawls.models import CrawlSchedule
    from archivebox.personas.models import Persona

    set_persona_cookies(snapshot.crawl, "example.com")
    origin = configured_snapshot_admin.url
    reader = type(admin_user).objects.create_user(username="iris", is_staff=True)
    type(admin_user).objects.create_user(username="maya", is_staff=True)
    folder = Folder.objects.create(name="Research", created_by=admin_user)
    folder.shared_with.add(reader)
    smart = Folder.objects.create(
        name="Public records",
        created_by=admin_user,
        rules={"field": "url", "lookup": "icontains", "value": "archives.gov"},
    )
    snapshot.folder = folder
    snapshot.save(update_fields=["folder"])
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title")
    tag = Tag.objects.create(name="research", created_by=admin_user)
    snapshot.tags.add(tag)
    schedule = CrawlSchedule.objects.create(template=crawl, schedule="@daily", created_by=admin_user)
    persona = Persona.objects.create(name="Research", created_by=admin_user, config={"PERMISSIONS": "private"})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page()
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()

        def open_share(record):
            route = f"admin:{record._meta.app_label}_{record._meta.model_name}_change"
            page.goto(origin + reverse(route, args=[record.pk]))
            expect(page.locator("select[name=permissions], #id_permissions_config")).to_have_count(0)
            page.locator(".admin-toolbar [data-change-share]").click()
            dialog = page.get_by_role("dialog", name="Share")
            expect(dialog).to_be_visible()
            return dialog

        dialog = open_share(result)
        expect(dialog.locator(".abx-share-heading")).to_have_text(f"Share: {snapshot.url}")
        dialog.get_by_label("Add person").select_option(label="maya")
        dialog.get_by_label("Access for maya").select_option("write")
        dialog.get_by_role("button", name="Inherited from Research").click()
        parent = page.get_by_role("dialog", name="Share: Folder Research")
        parent.get_by_role("button", name="Close").click()
        expect(dialog.get_by_label("Access for maya")).to_have_value("write")
        dialog.get_by_role("button", name="Inherited from Research").click()
        parent.get_by_label("Access for iris").select_option(label="Editor")
        parent.locator("[data-share-save]").click()
        parent.get_by_role("checkbox").check()
        parent.get_by_role("button", name="Share anyway").click()
        expect(parent.locator("option[selected]", has_text="Editor")).to_have_count(1)
        parent.get_by_role("button", name="Close").click()
        expect(dialog.get_by_label("Access for iris")).to_have_value("write")
        expect(dialog.get_by_label("Access for maya")).to_have_value("write")
        expect(dialog.locator("[data-share-save]")).to_be_visible()
        page.keyboard.press("Escape")
        dialog = open_share(result)
        expect(dialog.get_by_label("Access for maya")).to_have_count(0)
        dialog.get_by_role("button", name="Inherited from Research").click()
        parent.get_by_label("Owner", exact=True).select_option(label="maya")
        parent.locator("[data-share-save]").click()
        parent.get_by_role("checkbox").check()
        parent.get_by_role("button", name="Share anyway").click()
        expect(dialog.get_by_label("Access for maya")).to_have_value("write")
        expect(dialog.get_by_label("Access for maya")).to_be_disabled()
        page.keyboard.press("Escape")

        for record, label in [(folder, "Folder Research"), (smart, "Smart Folder Public records")]:
            dialog = open_share(record)
            expect(dialog.locator(".abx-share-heading")).to_have_text(f"Share: {label}")
            dialog.get_by_role("button", name="Export", exact=True).click()
            formats = dialog.get_by_role("menu", name="Export snapshots")
            csv_url = require(formats.get_by_role("menuitem", name="CSV").get_attribute("href"))
            assert parse_qs(urlsplit(csv_url).query)["folder"] == [str(record.pk)]
            page.keyboard.press("Escape")
            expect(formats).to_be_hidden()
            expect(dialog.get_by_role("menuitemradio")).to_have_count(2)
            expect(dialog.get_by_label("Add person")).to_be_visible()
            dialog.get_by_role("menuitemradio", name="Private").click()
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/set-permissions/")) as saved:
                dialog.locator("[data-share-save]").click()
            if "review" in saved.value.json():
                dialog.get_by_role("checkbox").check()
                dialog.get_by_role("button", name="Share anyway").click()
            expect(dialog.get_by_role("menuitemradio", name="Private")).to_be_checked()
            page.keyboard.press("Escape")
            page.locator('button[name="_continue"]').click()
            expect(page.locator(".messagelist")).to_contain_text("changed successfully")

        for record, key in [(tag, "tag"), (schedule, "crawl_schedule"), (persona, "persona")]:
            dialog = open_share(record)
            link = reverse("admin:core_snapshot_changelist", query={key: record.pk})
            expect(dialog.get_by_label("Share URL")).to_have_value(origin + link)
            dialog.get_by_role("button", name="Export", exact=True).click()
            formats = dialog.get_by_role("menu", name="Export snapshots")
            csv_url = require(formats.get_by_role("menuitem", name="CSV").get_attribute("href"))
            assert parse_qs(urlsplit(csv_url).query)[key] == [str(record.pk)]
            page.keyboard.press("Escape")
            expect(formats).to_be_hidden()
            expect(dialog.get_by_role("link", name="Edit individual snapshot permissions")).to_have_attribute("href", link)
            expect(dialog.get_by_label("Add person")).to_have_count(0)
            if key == "persona":
                dialog.get_by_role("menuitemradio", name="Unlisted").click()
                page.keyboard.press("Escape")
                page.locator('.admin-toolbar button[name="_continue"]').click()
                expect(page.locator(".messagelist")).to_contain_text("changed successfully")
            else:
                expect(dialog.get_by_role("menuitemradio")).to_have_count(0)
        browser.close()
    assert folder.editors.filter(pk=reader.pk).exists()
    for record in (folder, smart):
        record.refresh_from_db()
        assert record.permissions == "private"
    persona.refresh_from_db()
    assert persona.config is not None
    assert persona.config["PERMISSIONS"] == "unlisted"


@pytest.mark.django_db(transaction=True)
def test_add_form_sharing(configured_snapshot_admin, browser_runtime, admin_user):
    from playwright.sync_api import expect, sync_playwright
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Folder
    from archivebox.personas.models import Persona

    origin = configured_snapshot_admin.url
    url = "https://www.loc.gov/collections/"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.goto(origin + "/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        for route, choices in [
            ("admin:core_snapshot_add", 3),
            ("admin:core_folder_add", 2),
            ("admin:personas_persona_add", 3),
            ("admin:crawls_crawl_add", 3),
            ("add", 3),
        ]:
            page.goto(origin + reverse(route))
            if route == "admin:core_snapshot_add":
                expect(page).to_have_url(origin + reverse("add"))
                continue
            if route in ("admin:core_folder_add", "admin:personas_persona_add"):
                page.locator("#id_name").fill("Research")
            elif route == "admin:crawls_crawl_add":
                page.locator("#id_urls").fill("https://www.archives.gov/")
            else:
                page.locator('#add-form [name="url"]').fill(url)
            expect(
                page.locator("select[name=permissions],select[name=permissions_config],select[data-config-key=PERMISSIONS]"),
            ).to_have_count(0)
            toggle = page.locator("[data-change-share]")
            toggle.click()
            dialog = page.get_by_role("dialog", name="Share")
            expect(dialog.get_by_role("menuitemradio")).to_have_count(choices)
            expect(dialog.get_by_label("Share URL")).not_to_be_visible()
            expect(dialog.get_by_label("Add person")).not_to_be_visible()
            dialog.get_by_role("menuitemradio", name="Private").click()
            expect(toggle).to_contain_text("Private")
            toggle.click()
            expect(dialog.get_by_role("menuitemradio", name="Private")).to_be_checked()
            page.keyboard.press("Escape")
            if route != "add":
                page.locator('.admin-toolbar button[name="_save"]').click()
                expect(page.locator(".messagelist")).to_contain_text("successfully")
        page.locator("#submit").click()
        page.wait_for_url(lambda value: "/add/" not in value)
        browser.close()
    assert Folder.objects.get(name="Research").permissions == "private"
    assert Persona.objects.get(name="Research").permissions == "private"
    assert Crawl.objects.get(urls="https://www.archives.gov/").permissions == "private"
    saved = Crawl.objects.get(urls=url)
    assert saved.permissions == "private"
    [snapshot] = saved.create_snapshots_from_urls()
    assert saved.snapshot_set.get(pk=snapshot.pk, url=url).permissions == saved.permissions
