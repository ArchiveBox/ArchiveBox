# ci-runner: hosted
# ci-workers: 1
# Keep the concurrent-capture assertion on real admission without competing
# pytest workers on the same runner. I/O pressure can correctly serialize it.
"""Live progress UI tests."""

from archivebox.tests import profile_stats, require, user_manager
import os
import re
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from archivebox.tests.conftest import ADMIN_TEST_HOST, grant, set_machine_config
from archivebox.tests.conftest import cli_env, resolve_abxpkg_binary_env, resolve_abxpkg_chrome_env, run_archivebox_cmd
from archivebox.tests.test_archive_result_service import _run_shipped_snapshot_hook
from archivebox.tests.test_crawl_memory_admission import fresh_memory_history as fresh_memory_history

pytestmark = pytest.mark.django_db(transaction=True)


def test_live_progress_keeps_surviving_snapshot_cards_after_adjacent_rows_finish(live_server, browser_runtime, admin_user, crawl, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import enumerate as threads
    from urllib.parse import urlsplit

    from django.core.cache import caches
    from django.db import connections
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.progressmonitor.collection import crawl_summary

    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    now = timezone.now()
    Crawl.objects.filter(pk=crawl.pk).update(
        status=Crawl.StatusChoices.STARTED,
        created_at=now - timedelta(days=20),
        modified_at=now,
        max_depth=1,
        config={
            **crawl.config,
            "CRAWL_MAX_URLS": 6,
            "CRAWL_MAX_SIZE": 40_000_000,
            "SNAPSHOT_MAX_SIZE": 10_000_000,
            "CRAWL_TIMEOUT": 30 * 86400,
        },
    )
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://example.com/queued/{index}",
                status=Snapshot.StatusChoices.QUEUED,
                timestamp=str(now.timestamp() + index),
            )
            for index in range(5)
        ],
    )
    snapshots.sort(key=lambda snapshot: snapshot.id)
    deleted = [snapshot.id for snapshot in snapshots[1:3]]
    surviving = [str(snapshot.id) for snapshot in snapshots[:1] + snapshots[3:]]

    # Start with a sampled failure. Otherwise the initial zero and the
    # two newly sealed cards race the independent tree and totals refreshes.
    failed = Snapshot.objects.create(
        crawl=crawl,
        url="https://www.postgresql.org/docs/",
        status="sealed",
        created_at=now - timedelta(days=16),
        downloaded_at=now,
        output_size=8_000_000,
    )
    navigation = ArchiveResult.objects.create(
        snapshot=failed,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status="failed",
        start_ts=now - timedelta(seconds=12),
        end_ts=now,
    )
    crawl_summary(crawl.pk, completed=1)
    for thread in threads():
        if thread.name == "crawl-summary":
            thread.join(timeout=10)
    assert require(crawl_summary(crawl.pk))["failed"] == 1

    def seal_finished_snapshots():
        try:
            # Only one of the two newly sealed URLs has recorded hook times.
            ArchiveResult.objects.create(
                snapshot_id=deleted[0],
                plugin="wget",
                hook_name="on_Snapshot__wget",
                status="succeeded",
                start_ts=now - timedelta(seconds=6),
                end_ts=now,
            )
            return Snapshot.objects.filter(pk__in=deleted).update(
                status=Snapshot.StatusChoices.SEALED,
                downloaded_at=now,
                retry_at=None,
                output_size=8_000_000,
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(viewport={"width": 440, "height": 670})
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        toggle = page.locator("#progress-collapse")
        if toggle.get_attribute("aria-expanded") == "false":
            toggle.click()
        rows = page.locator("#crawl-tree .snapshot-item[data-snapshot-id]")
        expect(rows).to_have_count(5)
        badges = page.locator("#crawl-tree .crawl-badges")
        # Current resource use stays visible even with mobile settings closed.
        resources = badges.get_by_role("group", name="Crawl resource usage")
        crawl_size = resources.locator('[title="Total saved output of all URLs in this crawl"]')
        expect(crawl_size).to_have_text("8 MB")
        expect(crawl_size.locator("svg")).to_be_visible()
        active_time = resources.locator('[title="Time with at least one capture running"]')
        expect(active_time).to_be_visible()
        expect(badges.locator('[title="Average disk usage per completed snapshot"]')).to_be_hidden()
        page.get_by_role("button", name="Crawl settings").click()
        usage = badges.get_by_role("group", name="Disk usage")
        expect(badges.locator('[href$="#id_max_depth"]')).to_have_text("Depth 1")
        urls = badges.get_by_role("group", name="URLs", exact=True)
        timing = badges.get_by_role("group", name="Crawl time")
        count = urls.locator('[href$="#id_max_urls"]').first
        expect(count).to_have_text("URLs 6")
        expect(count.locator("b")).to_have_text("URLs")
        expect(count.locator("svg")).to_have_count(0)
        expect(resources.locator('b:not(:text-is("RAM")), [title^="Resident memory"] svg')).to_have_count(0)
        expect(badges.locator('.crawl-badge:not([href$="#id_max_urls"], [title^="Resident memory"]):not(:has(svg))')).to_have_count(0)
        expect(badges.locator('.crawl-resources ~ [aria-label="URLs"] ~ [href$="#id_max_depth"]')).to_have_count(1)
        expect(urls.locator('[href$="#id_max_urls"].error')).to_have_text("MAX 6")
        expect(badges.locator(".blocked")).to_have_count(0)
        per_url = usage.locator('[href$="#id_snapshot_max_size"].warning')
        expect(per_url).to_have_text("MAX 10 MB/URL")
        expect(per_url).to_have_attribute("title", re.compile("8 MB.*10 MB"))
        for badge, color in ((urls.locator(".error"), "rgb(220, 38, 38)"), (per_url, "rgb(217, 119, 6)")):
            expect(badge).to_have_css("border-bottom-width", "2px")
            expect(badge).to_have_css("border-bottom-color", color)
        # The 16 days spent in the queue count only toward the wall-clock timeout.
        expect(badges.locator('[title^="Maximum time per snapshot attempt"]')).to_have_count(0)
        expect(active_time).to_have_text("12s")
        expect(active_time.locator("svg")).to_be_visible()
        average_time = timing.locator('[title="Average active capture time per completed snapshot"]')
        expect(average_time).to_have_text("AVG 12s/URL")
        average_size = usage.locator('[title="Average disk usage per completed snapshot"]')
        expect(average_size).to_have_text("AVG 8 MB/URL")
        for average in (average_time, average_size):
            expect(average.locator("svg + b")).to_have_text("AVG")
            expect(average.locator("svg")).to_be_visible()
        expect(badges.locator(".crawl-usage:last-child")).to_have_attribute("aria-label", "Disk usage")
        header = page.locator("#crawl-tree .expanded > .crawl-header").first
        header.screenshot(path=str(tmp_path / "crawl-limits-light.png"))
        page.locator(".navbar-user-menu summary").click()
        page.get_by_role("switch", name="Dark mode").click()
        page.keyboard.press("Escape")
        expect(per_url).to_have_css("border-bottom-color", "rgb(237, 209, 149)")
        expect(urls.locator(".error")).to_have_css("border-bottom-color", "rgb(255, 153, 150)")
        header.screenshot(path=str(tmp_path / "crawl-limits-dark.png"))
        size = usage.locator('[href$="#id_crawl_max_size"]')
        elapsed = timing.locator('[href$="#id_crawl_timeout"]')
        # One completed URL is too early to project either crawl limit.
        expect(size).to_have_count(0)
        expect(elapsed).to_have_count(0)
        expect(badges.locator(".crawl-usage a:is(.warning, .error)")).to_have_count(2)
        expect(badges.locator(".warning")).to_have_count(1)
        row_list = rows.first.locator("..")
        assert row_list.evaluate("el => [...el.childNodes].some(node => node.nodeType === Node.TEXT_NODE && !node.textContent.trim())")
        original_rows = [
            page.locator(f'#crawl-tree .snapshot-item[data-snapshot-id="{snapshot_id}"]').element_handle() for snapshot_id in surviving
        ]

        assert writer.submit(seal_finished_snapshots).result(timeout=10) == 2

        expect(rows).to_have_count(3)
        # One result was insufficient. At this pace six URLs will cost 48 MB
        # and 32 days, but neither measured total has reached 80% yet.
        expect(size).to_have_text("MAX 40 MB")
        expect(elapsed).to_have_text("MAX 30d")
        expect(badges.locator(".projected")).to_have_count(2)
        expect(size).to_have_attribute("title", re.compile("24 MB used"))
        expect(crawl_size).to_have_text("24 MB")
        expect(size).to_have_class(re.compile(r"\bwarning\b"))
        expect(elapsed).to_have_class(re.compile(r"\bwarning\b"))
        expect(elapsed).to_have_css("border-bottom-width", "0px")
        expect(elapsed).to_have_attribute("title", re.compile("16d elapsed"))
        expect(average_time).to_have_text("AVG 9s/URL")
        expect(active_time).to_have_text("12s")
        # Keep per-URL values beside their caps when conditional badges wrap.
        for width in (320, 390, 1300, 440):
            page.set_viewport_size({"width": width, "height": 670})
            assert header.evaluate("""el => el.scrollWidth <= el.clientWidth && [...el.querySelectorAll('.crawl-usage > span')].every(
                pair => new Set([...pair.children].map(item => item.offsetTop)).size === 1
            )""")
            header.screenshot(path=str(tmp_path / f"crawl-usage-{width}.png"))
        assert rows.evaluate_all("cards => cards.map(card => card.dataset.snapshotId)") == surviving
        assert row_list.evaluate("el => [...el.childNodes].every(node => node.nodeType !== Node.TEXT_NODE || !node.textContent.trim())")
        assert all(row.evaluate("el => el.isConnected") for row in original_rows)
        expect(rows.locator(".snapshot-queued-icon")).to_have_count(3)
        expect(rows.locator(".status-badge.queued")).to_have_count(3)
        expect(rows.locator(".cancel-item-btn")).to_have_count(3)
                expect(rows.get_by_role("button", name="Cancel snapshot")).to_have_count(3)
                expect(page.get_by_role("button", name="Cancel crawl")).to_have_count(1)
        failures = page.locator("#crawl-tree .crawl-badge.failed")
        expect(failures).to_have_text("1")
        # A cold worker must not erase the badge. A sampled zero after a
        # successful retry must clear it, even if the sealed total is unchanged.
        with page.expect_response(lambda r: urlsplit(r.url).path == "/progress.json" and "tree=0" not in r.url) as cold:
            caches["progress"].clear()
            caches["default"].clear()
        assert cold.value.json()["active_crawls"][0]["failed_snapshots"] is None
        page.evaluate("() => new Promise(requestAnimationFrame)")
        expect(failures).to_have_text("1")
        expect(average_time).to_have_text("AVG 9s/URL")
        expect(active_time).to_have_text("12s")
        expect(size).to_have_attribute("title", re.compile("24 MB used"))
        expect(elapsed).to_have_attribute("title", re.compile("16d elapsed"))
        expect(badges.locator(".warning")).to_have_count(3)
        page.locator("#crawl-tree .crawl-stats").first.screenshot(path=str(tmp_path / "failure-count.png"))

        def finish_retry():
            try:
                return ArchiveResult.objects.filter(pk=navigation.pk).update(status="succeeded")
            finally:
                connections.close_all()

        assert writer.submit(finish_retry).result() == 1
        caches["progress"].clear()
        expect(failures).to_have_count(0, timeout=10000)
        with page.expect_response(lambda response: response.request.method == "PATCH") as patch:
            rows.first.locator(".cancel-item-btn").click()
        assert patch.value.ok, patch.value.status
        expect(rows).to_have_count(2)
        # The last poll must clear even the final card, when there's no
        # subsequent crawl to replace the tree.
        with page.expect_response(lambda response: response.request.method == "PATCH") as patch:
            page.locator('button[data-cancel-type="crawl"]').click()
        assert patch.value.ok, patch.value.status
        expect(rows).to_have_count(0)
        expect(page.locator("#crawl-tree .crawl-item")).to_have_count(0)
        browser.close()


def test_live_progress_reports_finished_browser_while_snapshot_processing_continues(
    live_server,
    browser_runtime,
    admin_user,
    crawl,
    snapshot,
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from urllib.parse import urlsplit

    from django.db import connections
    from playwright.sync_api import expect, sync_playwright

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.plugins.discovery import get_enabled_plugins, get_plugin_catalog

    # An empty PLUGINS setting selects the enabled defaults. The one
    # browser result is only the first of those planned hooks.
    planned = len(get_plugin_catalog().hooks("Snapshot", names=get_enabled_plugins(config=crawl.config)))
    assert planned > 1
    port = urlsplit(live_server.url).port
    origin = f"http://admin.archivebox.localhost:{port}"
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")

    now = timezone.now()
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED, modified_at=now)
    Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED, retry_at=now + timedelta(minutes=5))

    def finish_browser():
        try:
            return ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin="chrome",
                hook_name="on_Snapshot__01_chrome_tab.daemon.bg",
                status=ArchiveResult.StatusChoices.SUCCEEDED,
                start_ts=now,
                end_ts=timezone.now(),
            )
        finally:
            connections.close_all()

    def finish_snapshot():
        try:
            Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED, retry_at=None)
            Snapshot.objects.create(crawl=crawl, url="https://news.ycombinator.com/")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=browser_runtime["chrome_args"],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{origin}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        toggle = page.locator("#progress-collapse")
        if toggle.get_attribute("aria-expanded") == "false":
            toggle.click()
        pane = page.locator("#screencast-panel")
        expect(pane.locator(".screencast-placeholder-title")).to_have_text("Waiting for browser")

        writer.submit(finish_browser).result(timeout=10)
        expect(pane.locator(".screencast-placeholder-title")).to_have_text("Browser finished")
        expect(pane.locator(".screencast-url")).to_have_text(snapshot.url)
        card = page.locator(f'.snapshot-item[data-snapshot-id="{snapshot.pk}"]')
        # A crawl starts with one URL and often returns to one as siblings
        # finish. The hook grid should only open on an explicit choice.
        disclosure = card.locator(".snapshot-toggle")
        expect(disclosure).to_have_attribute("aria-expanded", "false")
        expect(card.locator(".extractor-list")).to_have_count(0)
        expect(card.locator(".hook-progress")).to_have_text(f"1/{planned}")
        expect(disclosure).not_to_contain_text("✓")
        disclosure.press("Enter")
        expect(disclosure).to_have_attribute("aria-expanded", "true")
        for label in (page.locator(".crawl-title-link"), card.locator(".snapshot-header-link")):
            label.hover()
            expect(label).to_have_css("text-decoration-line", "none")
        expect(card.locator(".snapshot-meta")).to_contain_text(f"1/{planned} extractors")
        expect(card).to_have_attribute("data-status", "started")
        expect(card.locator(".status-badge.started")).to_have_count(0)
        page.set_viewport_size({"width": 390, "height": 844})
        expect(card.locator(".snapshot-meta")).to_be_hidden()
        expect(card.locator(".snapshot-progress .progress-bar-container")).to_be_visible()
        page.set_viewport_size({"width": 1440, "height": 900})
        expect(card.locator(".snapshot-meta")).to_be_visible()
        expect(pane.locator(".screencast-frame")).not_to_have_attribute("href", f"/admin/crawls/crawl/{crawl.pk}/change/")

        def fail_navigation():
            try:
                for plugin, hook, error in (
                    ("chrome", "30_chrome_navigate", "Error: net::ERR_NAME_NOT_RESOLVED"),
                    ("screenshot", "50_screenshot", "Error: Error: net::ERR_NAME_NOT_RESOLVED"),
                    ("dom", "53_dom", "Source navigation failed"),
                    ("wget", "20_wget", "wget failed (exit=4)"),
                ):
                    ArchiveResult.objects.create(
                        snapshot=snapshot,
                        plugin=plugin,
                        hook_name=f"on_Snapshot__{hook}",
                        status=ArchiveResult.StatusChoices.FAILED,
                        output_str=error,
                        start_ts=now,
                        end_ts=timezone.now(),
                    )
            finally:
                connections.close_all()

        writer.submit(fail_navigation).result(timeout=10)
        expect(card.locator(".snapshot-meta")).to_contain_text("Page load failed · ERR_NAME_NOT_RESOLVED")
        expect(card.locator(".snapshot-meta")).to_contain_text("4 failed")
        expect(card.locator(".extractor-badge.failed")).to_have_count(4)
        expect(card.locator(".extractor-badge.failed.dependent")).to_have_count(2)
        expect(card.locator(".extractor-badge.failed.dependent").first).to_have_attribute("title", re.compile("ERR_NAME_NOT_RESOLVED"))
        assert card.locator(".extractor-badge").evaluate_all("badges => badges.every(badge => badge.offsetHeight === 18)")
        disclosure.click()
        expect(disclosure).to_have_attribute("aria-expanded", "false")
        # The compact count includes failures. Expanding the row reveals
        # which of the five finished hooks succeeded or failed.
        expect(disclosure.locator(".hook-progress")).to_have_text(f"5/{planned}")
        expect(disclosure).not_to_contain_text("✕")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(disclosure.locator(".hook-progress")).to_be_visible()
        page.set_viewport_size({"width": 1440, "height": 900})

        def add_parallel_snapshot():
            try:
                return Snapshot.objects.create(
                    crawl=crawl,
                    url="https://archivebox.io/",
                    depth=1,
                    status=Snapshot.StatusChoices.STARTED,
                    retry_at=timezone.now() + timedelta(minutes=5),
                )
            finally:
                connections.close_all()

        other = writer.submit(add_parallel_snapshot).result(timeout=10)
        expect(page.locator(".snapshot-toggle")).to_have_count(2)
        expect(card.locator(".extractor-list")).to_have_count(0)
        expect(card.locator(".snapshot-toggle")).to_contain_text("ERR_NAME_NOT_RESOLVED")
        expect(page.locator(".crawl-stats .done")).to_have_text("0/2")
        expect(page.locator(".crawl-stats")).not_to_contain_text("waiting")
        expect(page.locator(".crawl-stats .failed")).to_have_count(0)
        card.locator(".snapshot-toggle").click()
        expect(card.locator(".extractor-badge.failed")).to_have_count(4)
        expect(page.locator(f'.snapshot-item[data-snapshot-id="{other.pk}"] .snapshot-toggle')).to_contain_text("Depth 1")
        writer.submit(other.seal).result(timeout=10)
        writer.submit(finish_snapshot).result(timeout=10)
        expect(pane.locator(".screencast-placeholder-title")).to_have_text("Waiting for capture")
        expect(pane.locator(".screencast-url")).to_have_text("Crawl Job: example.com, example.org")
        expect(pane.locator(".screencast-url")).to_have_attribute("href", f"/admin/crawls/crawl/{crawl.pk}/change/")
        browser.close()


@pytest.fixture
def painted_http_server():
    """Serve a static page that can paint while an image keeps its load event pending."""

    request_started = Event()
    pending_images = {f"/pending-image/{index}": Event() for index in (1, 2)}
    release_images = Event()

    class PaintedBlockingHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in pending_images:
                pending_images[self.path].set()
                release_images.wait()
                self.send_response(204)
                self.end_headers()
                return

            body = b"""<!doctype html>
                <html><head><title>Still frame</title></head>
                <body style="background:#246;color:white"><h1>Visible page</h1></body></html>
            """
            if self.path in ("/?capture=1", "/?capture=2"):
                index = self.path[-1]
                if index == "1":
                    # A render-blocking stylesheet keeps the first Chrome
                    # surface blank while the other tab can already paint.
                    body = body.replace(b"</head>", b'<link rel="stylesheet" href="/pending-image/1"></head>')
                body = body.replace(b"</body>", f'<img src="/pending-image/{index}" alt=""></body>'.encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            request_started.set()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), PaintedBlockingHandler)
    thread = Thread(target=server.serve_forever, name="archivebox-test-painted-http-barrier")
    thread.start()
    yield SimpleNamespace(
        url=f"http://127.0.0.1:{server.server_port}/",
        request_started=request_started,
        pending_images=tuple(pending_images.values()),
        release_images=release_images,
    )
    release_images.set()
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def real_unscoped_hook_process(tmp_path):
    from archivebox.tests.conftest import run_test_hook

    snap_dir = tmp_path / "snapshot"
    output_dir = snap_dir / "hashes"
    output_dir.mkdir(parents=True)
    (snap_dir / "source.txt").write_text("real live progress input", encoding="utf-8")
    hook_path = Path(str(files("abx_plugins.plugins.hashes").joinpath("on_Snapshot__93_hashes.py")))
    process = run_test_hook(
        hook_path,
        output_dir,
        config={"ABXPKG_LIB_DIR": str(tmp_path / "lib"), "SNAP_DIR": str(snap_dir)},
        timeout=30,
        url="https://example.com/live-progress",
    )
    process.refresh_from_db()
    assert process.exit_code == 0, process.stderr
    return process


@pytest.fixture
def real_snapshot_hook_projection(snapshot, cached_abxpkg_lib_dir):
    snap_dir = Path(snapshot.output_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "source.txt").write_text("real projected hook input", encoding="utf-8")
    return _run_shipped_snapshot_hook(
        snapshot,
        plugin="hashes",
        hook_name="on_Snapshot__93_hashes.py",
        lib_dir=cached_abxpkg_lib_dir,
    )


@pytest.fixture
def snapshot_hook_without_result(real_snapshot_hook_projection):
    # Deleting a completed result also deletes its process history. Detach
    # the real hook first to exercise the interval before result persistence.
    process, result = real_snapshot_hook_projection
    result.process = None
    result.save(update_fields=["process"])
    result.delete()
    return process


@pytest.fixture
def real_second_snapshot_hook_process(snapshot, tmp_path):
    from archivebox.tests.conftest import run_test_hook

    snap_dir = Path(snapshot.output_dir)
    staticfile_dir = snap_dir / "staticfile"
    output_dir = snap_dir / "parse_txt_urls"
    staticfile_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    (staticfile_dir / "input.txt").write_text("plain text without links", encoding="utf-8")
    hook_path = Path(str(files("abx_plugins.plugins.parse_txt_urls").joinpath("on_Snapshot__71_parse_txt_urls.py")))
    process = run_test_hook(
        hook_path,
        output_dir,
        config={"ABXPKG_LIB_DIR": str(tmp_path / "lib"), "SNAP_DIR": str(snap_dir)},
        timeout=30,
        url=snapshot.url,
    )
    process.refresh_from_db()
    assert process.exit_code == 0, process.stderr
    return process


@pytest.fixture
def real_crawl_setup_process(snapshot, cached_abxpkg_lib_dir):
    from archivebox.tests.conftest import run_crawl_setup_hook

    return run_crawl_setup_hook(snapshot, cached_abxpkg_lib_dir)


def save_favicon(snapshot, filename="favicon.ico"):
    from shutil import copyfile

    from archivebox.core.models import ArchiveResult

    icon = Path(snapshot.output_dir) / "favicon/favicon.ico"
    icon.parent.mkdir(parents=True, exist_ok=True)
    copyfile(Path(__file__).parents[1] / "templates/static" / filename, icon)
    now = timezone.now()
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="favicon",
        hook_name="on_Snapshot__37_favicon.finite.bg.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        start_ts=now,
        end_ts=now,
        output_files={"favicon.ico": {"size": icon.stat().st_size, "mimetype": "image/x-icon"}},
    )
    return icon


class TestLiveProgressView:
    def test_live_progress_shared_chrome_setup(self, initialized_archive, painted_http_server, browser_runtime):
        env = cli_env(ARCHIVEBOX_MACHINE_ID="lemon", ABXPKG_LIB_DIR=str(browser_runtime["lib_dir"]))
        env.update(resolve_abxpkg_chrome_env(browser_runtime["lib_dir"], env))
        env.update(
            CHROME_ISOLATION="crawl",
            CHROME_HEADLESS="True",
            CHROME_SANDBOX="False",
            CHROME_WAIT_FOR="load",
            CHROME_PAGELOAD_TIMEOUT="90",
            CHROME_TIMEOUT="90",
            SNAPSHOT_MAX_SIZE="786432000",
        )
        runner = run_archivebox_cmd(
            ["add", "--plugins=chrome,title", f"{painted_http_server.url}?capture=2"],
            cwd=initialized_archive,
            env=env,
            wait=False,
        )
        # Keep Chrome alive across polls. Age the real setup rows past
        # the snapshot history window without waiting ten minutes in CI.
        check = """
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from archivebox.machine.models import Machine, Process
from archivebox.crawls.models import Crawl
crawl = Crawl.objects.get(status="started")
hooks = Process.objects.filter(pwd=str(crawl.output_dir / "chrome"), process_type="hook")
launch = hooks.get(status="running", cmd__0__endswith="chrome_launch.daemon.bg.js")
wait = hooks.get(exit_code=0, cmd__0__endswith="chrome_wait.js")
local = launch.machine_id == Machine.current().pk
if local:
    hooks.update(modified_at=timezone.now() - timedelta(minutes=11))
client = Client()
client.force_login(get_user_model().objects.get(is_superuser=True))
# Navigation can start before the first process measurement. Follow the
# same polls as an open monitor while the real browser is still loading.
import time
deadline = time.monotonic() + 5
while True:
    r = client.get("/progress.json", {"expanded_crawl": str(crawl.pk)}, HTTP_HOST="admin.archivebox.localhost:8000")
    assert r.status_code == 200, r.content
    job = next(item for item in r.json()["active_crawls"] if item["id"] == str(crawl.pk))
    if "ram_bytes" in job or time.monotonic() >= deadline:
        break
    time.sleep(0.25)
setup = {item["label"]: item for item in job["setup_plugins"]}
assert {"chrome launch", "chrome wait", "chrome kill zombies"} <= setup.keys(), setup
badge = setup["chrome launch"]
assert badge["id"] == str(launch.pk) and badge["status"] == "succeeded", badge
assert "started_at" not in badge and "pid" not in badge, badge
assert badge["elapsed"] == round((wait.ended_at - launch.started_at).total_seconds(), 1), badge
assert (job["worker_pid"] is not None) == local
assert job["ram_bytes"] > 0, job.keys()
assert job["cpu_percent"] >= 0, job.keys()
assert job["max_snapshot_size_display"] == "750 MB"
# The first URL is still loading. It contributes to active time before
# there is any completed URL to use for the per-snapshot average.
from archivebox.progressmonitor.collection import capture_times
timings = capture_times(crawl.pk, None, timezone.now())
assert timings["active_time"] > 0, timings
assert timings["avg_snapshot_time"] is None, timings
launch.refresh_from_db()
assert launch.status == "running"
print(local)
"""
        try:
            assert painted_http_server.pending_images[1].wait(timeout=60)
            for node in ("lime", "lemon", "lime"):
                response = run_archivebox_cmd(
                    ["manage", "shell", "-c", check],
                    cwd=initialized_archive,
                    env={**env, "ARCHIVEBOX_MACHINE_ID": node, "SNAPSHOT_MAX_SIZE": "104857600"},
                )
                assert response.returncode == 0, response.stderr
                assert response.stdout.strip().splitlines()[-1] == str(node == "lemon")
        finally:
            painted_http_server.release_images.set()
            runner.communicate(timeout=120)
        assert runner.returncode == 0, runner.stderr

    def test_crawl_badges_use_full_header_width(self, crawl, admin_user, live_server, browser_runtime, real_crawl_setup_process, tmp_path):
        from urllib.parse import urlsplit

        from playwright.sync_api import expect, sync_playwright

        from archivebox.personas.models import Persona
        from archivebox.tests.conftest import run_test_hook

        # Run the wait hook without a launched browser so this crawl has both
        # a successful cleanup and a real, actionable setup failure.
        chrome = Path(str(files("abx_plugins.plugins.chrome")))
        wait = run_test_hook(
            chrome / "on_CrawlSetup__91_chrome_wait.js",
            Path(crawl.output_dir) / "chrome",
            config={
                **resolve_abxpkg_binary_env(browser_runtime["lib_dir"], deps_from=chrome / "config.json"),
                "CRAWL_DIR": str(crawl.output_dir),
                "CHROME_ISOLATION": "crawl",
                "CHROME_TIMEOUT": 5,
            },
            url="https://archivebox.io/",
        )
        assert wait.exit_code == 1 and "No Chrome session" in wait.stderr

        port = urlsplit(live_server.url).port
        origin = f"http://admin.archivebox.localhost:{port}"
        set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
        crawl.persona = Persona.objects.create(name="Daily browsing", created_by=admin_user)
        crawl.tags_str = "hacker-news,daily"
        crawl.save()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=browser_runtime["chrome_args"],
            )
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})

                # Hold the real script until the control's pre-initialization state is visible.
                def hold_progress_script(route):
                    # The route client uses system DNS outside Chromium's
                    # *.localhost resolver. Keep Django's virtual host intact.
                    response = route.fetch(
                        url=route.request.url.replace(origin, f"http://127.0.0.1:{port}", 1),
                        headers={**route.request.headers, "Host": urlsplit(origin).netloc},
                    )
                    route.fulfill(
                        response=response,
                        body="window.runProgressMonitor = () => {\n" + response.text() + "\n};",
                    )

                page.route("**/progress-monitor.js*", hold_progress_script)
                page.goto(f"{origin}/admin/login/?next=/admin/")
                page.locator("#id_username").fill(admin_user.username)
                page.locator("#id_password").fill("testpassword")
                page.locator('input[type="submit"]').click()
                toggle = page.locator("#progress-collapse")
                expect(toggle).to_be_disabled()
                page.wait_for_function("typeof window.runProgressMonitor === 'function'")
                page.evaluate("window.runProgressMonitor()")
                expect(toggle).to_be_enabled()
                if toggle.get_attribute("aria-expanded") == "false":
                    toggle.click()
                header = page.locator(f'.crawl-item[data-crawl-id="{crawl.pk}"] .crawl-header')
                expect(header).to_be_visible()
                setup = header.locator("..").locator(".crawl-setup")
                expect(setup.locator(".extractor-badge")).to_have_count(1)
                expect(setup.locator(".extractor-badge.failed")).to_contain_text("chrome wait")
                # Setup has no measurements yet and no limit is at risk.
                expect(header.locator('[href$="#id_max_depth"]')).to_have_count(0)
                expect(header.locator(".crawl-usage :is(.warning, .error, .blocked)")).to_have_count(0)
                expect(header.locator('[title^="Average "]')).to_have_count(0)
                assert header.locator(".crawl-badges > span").evaluate_all("rows => new Set(rows.map(row => row.offsetTop)).size") == 1
                for width in [1440, 1024, 901, 768, 390, 320]:
                    page.set_viewport_size({"width": width, "height": 900})
                    layout = header.evaluate("""header => {
                        const info = header.querySelector('.crawl-info').getBoundingClientRect();
                        const link = header.querySelector('.crawl-header-link').getBoundingClientRect();
                        return {infoWidth: info.width, linkWidth: link.width,
                            overflow: header.scrollWidth - header.clientWidth,
                            clipped: [...header.querySelectorAll('.crawl-badge')].filter(
                                badge => badge.scrollWidth > badge.clientWidth + 1
                            ).map(badge => badge.textContent)};
                    }""")
                    assert layout["infoWidth"] >= layout["linkWidth"] - 1, layout
                    assert layout["overflow"] <= 1, layout
                    assert layout["clipped"] == [], layout
                    card = header.locator("..")
                    hook_labels = card.locator(".extractor-badge .badge-label")
                    expect(hook_labels.first).to_be_visible()
                    assert hook_labels.evaluate_all("""labels => labels.every(label =>
                        label.scrollWidth <= label.clientWidth + 1 && label.scrollHeight <= label.clientHeight + 1
                    )""")
                    card.screenshot(path=str(tmp_path / f"crawl-header-{width}.png"))
                # A progress refresh should never close the settings mid-edit.
                settings = header.get_by_role("button", name="Crawl settings")
                persona = header.get_by_role("link", name="Edit persona config: Daily browsing")
                expect(persona).not_to_be_visible()
                with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json"):
                    settings.click()
                expect(persona).to_be_visible()
                expect(
                    header.locator('.crawl-badges > [title="Edit persona config"] + [aria-label="URLs"] + [href$="#id_tags_editor"]'),
                ).to_have_count(1)
                expect(header.locator('[title^="Average "]')).to_have_count(0)
                expect(persona).to_have_attribute("href", f"/admin/personas/persona/{crawl.persona_id}/change/")
                settings.press("Enter")
                expect(persona).not_to_be_visible()
                print(f"Crawl header screenshots: {tmp_path}")
            finally:
                browser.close()

    @pytest.mark.parametrize("title", ["", "Why Children Aren't Behaving, And What You Can Do About It " * 3])
    def test_snapshot_header_uses_available_width_on_small_screens(
        self,
        snapshot,
        admin_user,
        live_server,
        browser_runtime,
        real_snapshot_hook_projection,
        tmp_path,
        title,
    ):
        from datetime import timedelta
        from urllib.parse import urlsplit

        from playwright.sync_api import expect, sync_playwright

        from archivebox.core.models import Snapshot
        from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

        port = urlsplit(live_server.url).port
        set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
        # Keep a real capture with its completed hashes hook visible between
        # hooks, alongside an ordinary queued capture.
        Snapshot.objects.filter(pk=snapshot.pk).update(
            title=title,
            url="https://www.npr.org/sections/ed/2018/06/02/611082566/why-children-arent-behaving-and-what-you-can-do-about-it",
            permissions="public",
            status=Snapshot.StatusChoices.STARTED,
            retry_at=timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
        )
        queued = Snapshot.objects.create(crawl=snapshot.crawl, url="https://example.org/queued/" + "long-path/" * 20)
        origin = f"http://admin.archivebox.localhost:{port}"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
            )
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.goto(f"{origin}/admin/login/")
                page.locator("#id_username").fill(admin_user.username)
                page.locator("#id_password").fill("testpassword")
                page.locator('input[type="submit"]').click()
                page.wait_for_url(f"{origin}/admin/")
                for surface, url in [
                    ("admin", f"{origin}/admin/crawls/crawl/{snapshot.crawl_id}/change/"),
                    ("public", f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}"),
                ]:
                    page.goto(url)
                    card = page.locator(f'#progress-monitor .snapshot-item[data-snapshot-id="{snapshot.pk}"]')
                    if surface == "admin":
                        waiting = page.locator(f'#progress-monitor .snapshot-item[data-snapshot-id="{queued.pk}"]')
                        expect(waiting).to_be_visible()
                        # A queued URL should stay in its column when capture starts,
                        # even if the site has no saved icon or hooks wrap on mobile.
                        for width in (320, 390, 520, 768, 1280):
                            page.set_viewport_size({"width": width, "height": 844})
                            for active_name, queued_name in (
                                (".snapshot-title", ".snapshot-queued-label"),
                                (".cancel-item-btn", ".cancel-item-btn"),
                                (".snapshot-favicon", ".snapshot-favicon"),
                            ):
                                left = card.locator(active_name).bounding_box()
                                right = waiting.locator(queued_name).bounding_box()
                                assert left and right and abs(left["x"] - right["x"]) < 1, (width, active_name, left, right)
                        card.locator(".snapshot-toggle").click()
                    expect(card.locator(".snapshot-info")).to_be_visible()
                    for width in [390, 320, 520, 768, 1280]:
                        page.set_viewport_size({"width": width, "height": 844})
                        card.screenshot(path=str(tmp_path / f"progress-{surface}-{width}.png"))
                        layout = card.evaluate("""card => {
                            const box = selector => card.querySelector(selector).getBoundingClientRect();
                            const info = box('.snapshot-info');
                            const link = box('.snapshot-header-link');
                            const header = box('.snapshot-header');
                            const title = box('.snapshot-title');
                            const url = box('.snapshot-url');
                            const progress = box('.snapshot-progress');
                            return {infoWidth: info.width, linkWidth: link.width,
                                headerHeight: header.height, titleHeight: title.height,
                                titleLineHeight: parseFloat(getComputedStyle(card.querySelector('.snapshot-title')).lineHeight),
                                urlHeight: url.height, progressTop: progress.top, infoBottom: info.bottom,
                                started: !!card.querySelector('.status-badge.started'), metaHeight: box('.snapshot-meta').height,
                                right: card.getBoundingClientRect().right,
                                overflow: card.scrollWidth - card.clientWidth};
                        }""")
                        assert layout["overflow"] <= 1, layout
                        assert layout["right"] <= width, layout
                        assert layout["headerHeight"] < 160, layout
                        assert layout["titleHeight"] <= layout["titleLineHeight"] + 1, layout
                        assert not layout["started"], layout
                        assert layout["urlHeight"] < 25, layout
                        if width <= 900:
                            assert layout["infoWidth"] >= layout["linkWidth"] - 1, layout
                            assert layout["progressTop"] >= layout["infoBottom"], layout
                            assert layout["metaHeight"] == 0, layout
                            assert layout["headerHeight"] <= 72, layout
                        else:
                            assert layout["metaHeight"] > 0, layout
                    if surface == "admin":
                        queued_card = page.locator(f'#progress-monitor .snapshot-item[data-snapshot-id="{queued.pk}"]')
                        expect(queued_card).to_be_visible()
                        page.set_viewport_size({"width": 320, "height": 844})
                        assert require(queued_card.bounding_box())["height"] < 50
                print(f"Progress layout screenshots: {tmp_path}")
            finally:
                browser.close()

    @pytest.mark.parametrize(
        ("status", "declared", "output_str", "expected_path"),
        [
            ("noresults", False, "Not a shared draw.io diagram", None),
            ("skipped", False, "Could not load diagram.svg", None),
            ("failed", False, "Could not load diagram.svg", None),
            ("failed", True, "Could not finish diagram.svg", "drawio/partial.svg"),
            ("started", True, "Downloading diagram.svg", "drawio/partial.svg"),
            ("succeeded", False, "drawio/diagram.svg", "drawio/diagram.svg"),
        ],
    )
    def test_live_progress_links_declared_files_and_successful_legacy_outputs(
        self,
        client,
        admin_user,
        crawl,
        snapshot,
        status,
        declared,
        output_str,
        expected_path,
    ):
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED, retry_at=now)
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED, retry_at=None)
        output_files = {}
        if expected_path:
            output = Path(snapshot.output_dir) / expected_path
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text('<svg xmlns="http://www.w3.org/2000/svg"><title>Partial</title></svg>')
            if declared:
                output_files = {"partial.svg": {"size": output.stat().st_size, "mimetype": "image/svg+xml"}}
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="drawio",
            hook_name="on_Snapshot__53_drawio.js",
            status=status,
            output_str=output_str,
            output_files=output_files,
            start_ts=now,
        )
        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        active_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.pk))
        plugin = next(item for item in active_snapshot["all_plugins"] if item["id"] == str(result.pk))
        assert plugin["status"] == status
        if expected_path:
            assert plugin["output_path"] == expected_path
            assert plugin["output_url"].endswith(f"#{expected_path}")
        else:
            assert "output_path" not in plugin
            assert "output_url" not in plugin

    def test_live_progress_uses_existing_indexes_and_cached_totals(self, client, admin_user, crawl, snapshot):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED, downloaded_at=None, output_size=1234)
        ArchiveResult.objects.create(snapshot=snapshot, plugin="search_backend_sonic", status=ArchiveResult.StatusChoices.QUEUED)
        client.force_login(admin_user)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        query_sql = [query["sql"] for query in queries]
        assert response.status_code == 200, response.content
        payload = response.json()
        active_crawl = next(item for item in payload["active_crawls"] if item["id"] == str(crawl.pk))
        assert active_crawl["total_snapshots"] == 1
        assert active_crawl["crawl_output_size"] is None
        assert active_crawl["failed_snapshots"] is None
        assert active_crawl["crawl_output_size_display"] == "…"
        deadline = time.monotonic() + 5
        while active_crawl["crawl_output_size"] is None and time.monotonic() < deadline:
            time.sleep(0.05)
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            active_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
        assert active_crawl["cancelled_snapshots"] == 1
        assert active_crawl["failed_snapshots"] == 0
        assert active_crawl["crawl_output_size"] == 1234
        assert payload["indexing_queued"] == 1
        assert not any("SUM(" in sql or 'COUNT("core_snapshot"."downloaded_at")' in sql for sql in query_sql)
        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='index'")
                indexes = {row[0] for row in cursor.fetchall()}
            assert "archiveresult_progress_idx" not in indexes
            assert "snapshot_progress_totals_idx" not in indexes
            aggregates = [sql for sql in query_sql if "GROUP BY" in sql]
            assert aggregates
            with connection.cursor() as cursor:
                for sql in aggregates:
                    cursor.execute("EXPLAIN QUERY PLAN " + sql)
                    plan = " ".join(str(row) for row in cursor.fetchall())
                    if 'FROM "core_snapshot"' in sql:
                        assert "COVERING INDEX" in plan, plan
                    else:
                        # Both existing status indexes can satisfy this lookup.
                        # Require a status-keyed search, not one planner choice's
                        # index name; a full scan must still fail below.
                        assert re.search(r"SEARCH core_archiveresult USING (?:COVERING )?INDEX \S+ \(status=\?", plan), plan
                        assert re.search(r"SEARCH core_archiveresult USING (?:COVERING )?INDEX \S+ \(process_id=\?", plan), plan
                        # Interrupted results must be excluded before aggregation,
                        # without reading their old Process rows one at a time.
                        assert "LEFT-JOIN" not in plan, plan
                    assert "SCAN " not in plan, plan

        # Size/cancellation samples are shared by tabs while status counts stay
        # current on every request.
        Snapshot.objects.filter(pk=snapshot.pk).update(output_size=4321)
        with CaptureQueriesContext(connection) as cached_queries:
            for _ in range(5):
                response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
                assert response.status_code == 200, response.content
                cached_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
                assert cached_crawl["crawl_output_size"] == 1234
        assert not any("SUM(" in query["sql"] for query in cached_queries)

    def test_live_progress_samples_batches_without_leaking_other_snapshots(self, client, admin_user, crawl, snapshot):
        from datetime import timedelta
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        now = timezone.now()
        Snapshot.objects.bulk_create(
            [
                Snapshot(
                    crawl=crawl,
                    url=f"https://example.com/batch/{i}",
                    timestamp=str(now.timestamp() + i + 1),
                    status=Snapshot.StatusChoices.SEALED,
                    downloaded_at=now if i % 2 else None,
                    output_size=i + 1,
                )
                for i in range(305)
            ],
        )
        # Exercise both a timestamp tie crossing batch boundaries and advancing
        # to a new timestamp. A started snapshot must not enter sealed totals.
        Snapshot.objects.filter(crawl=crawl, status=Snapshot.StatusChoices.SEALED).update(modified_at=now)
        Snapshot.objects.filter(crawl=crawl, output_size__gt=250).update(modified_at=now + timedelta(seconds=1))
        Snapshot.objects.filter(pk=snapshot.pk).update(output_size=9999)
        client.force_login(admin_user)
        deadline = time.monotonic() + 5
        while True:
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            totals = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
            if totals["crawl_output_size"] is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert totals["crawl_output_size"] == sum(range(1, 306))
        assert totals["disk_bytes"] == sum(range(1, 306)) + 9999
        assert totals["cancelled_snapshots"] == 153
        assert totals["total_snapshots"] == 306
        assert totals["completed_snapshots"] == 305

        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED, config={"PERMISSIONS": "public"})
        client.logout()
        deadline = time.monotonic() + 5
        while True:
            response = client.get(reverse("live_progress"), {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            scoped = response.json()["active_crawls"][0]
            if scoped["crawl_output_size"] is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert scoped["total_snapshots"] == 1
        assert scoped["crawl_output_size"] == 9999
        assert "disk_bytes" not in scoped
        assert scoped["cancelled_snapshots"] == 1

    def test_live_cover_probe_before_page_paints(self, admin_client, snapshot):
        from archivebox.core.models import Snapshot

        url = reverse("admin:core_snapshot_preview", args=(snapshot.pk,))
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED)
        probe = admin_client.get(url, {"after": timezone.now().timestamp()}, HTTP_HOST=ADMIN_TEST_HOST)
        assert probe.status_code == 204
        assert set(probe.headers["Cache-Control"].split(", ")) == {"no-store", "private", "no-cache", "max-age=0", "must-revalidate"}
        assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404

    def test_live_progress_keeps_saved_screenshot_after_tab_closes(self, client, admin_user, crawl, snapshot):
        from shutil import copyfile

        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED)
        image = Path(snapshot.output_dir) / "screenshot/screenshot.png"
        image.parent.mkdir(parents=True, exist_ok=True)
        copyfile(Path(__file__).parents[2] / "publicsite/assets/social-card.png", image)
        icon = save_favicon(snapshot)
        now = timezone.now()
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="screenshot",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            start_ts=now,
            end_ts=now,
            output_files={"screenshot.png": {"size": image.stat().st_size, "mimetype": "image/png"}},
        )
        client.force_login(admin_user)
        query = {"poll": "1", "expanded_crawl": "", "crawl_id": str(crawl.pk)}
        endpoint = reverse("live_progress")
        # The same collapsed tree can be cached in both modes as the rate changes.
        live = client.get(endpoint, query, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert not live.get("screencasts")
        saved = client.get(endpoint, {**query, "screenshots": "1"}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert saved["active_crawls"][0]["active_snapshots"] == []
        (tab,) = saved["screencasts"]
        assert tab["id"] == str(snapshot.pk)
        assert tab["status"] == Snapshot.StatusChoices.SEALED
        favicon = client.get(tab["favicon_url"], HTTP_HOST=ADMIN_TEST_HOST)
        assert favicon.status_code == 200
        assert b"".join(favicon.streaming_content) == icon.read_bytes()
        assert tab["loaded_at"] == now.timestamp()
        assert not tab["screencast_url"]
        # Opening the same capture in its admin change page must still use
        # the thumbnail route, which can reach the owner before publication.
        scoped = client.get(endpoint, {"snapshot_id": str(snapshot.pk), "screenshots": "1"}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert scoped["screencasts"][0]["preview_url"] == tab["preview_url"]
        response = client.get(tab["preview_url"], HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert response["Content-Type"].startswith("image/")

    @pytest.mark.parametrize("scope", ["collection", "crawl", "snapshot"])
    def test_live_progress_does_not_inspect_archive_files(self, client, admin_user, crawl, snapshot, scope):
        import sys
        from archivebox.core.models import Snapshot
        from archivebox.core.routes_util import get_snapshot_host
        from archivebox.crawls.models import Crawl
        from archivebox.config.constants import CONSTANTS
        from archivebox.tests.test_snapshot_output_stacks import save_output

        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED, config={"PERMISSIONS": "public"})
        for plugin in ("favicon", "screenshot", "readability"):
            save_output(snapshot, plugin, extra_files=tuple(f"asset-{index}.html" for index in range(64)))
        client.force_login(admin_user)
        query = {f"{scope}_id": str(snapshot.pk if scope == "snapshot" else crawl.pk)} if scope != "collection" else {}
        host = get_snapshot_host(str(snapshot.pk)) if scope == "snapshot" else ADMIN_TEST_HOST
        # Warm imports/settings, then observe real calls without replacing any
        # filesystem API or the endpoint under test.
        assert client.get(reverse("live_progress"), query, HTTP_HOST=host).status_code == 200
        filesystem_calls = []
        storage_roots = (CONSTANTS.ARCHIVE_DIR, CONSTANTS.PERSONAS_DIR)

        def observe(frame, event, arg):
            if event == "call" and frame.f_code.co_name in {"stat", "lstat", "open", "iterdir", "glob", "rglob"}:
                path = frame.f_locals.get("self")
                if isinstance(path, Path) and any(path.is_relative_to(root) for root in storage_roots):
                    filesystem_calls.append(str(path))
            if event == "c_call" and arg in (os.scandir, os.listdir):
                filesystem_calls.append(arg.__name__)

        previous_profile = sys.getprofile()
        sys.setprofile(observe)
        try:
            response = client.get(reverse("live_progress"), query, HTTP_HOST=host)
        finally:
            sys.setprofile(previous_profile)
        assert response.status_code == 200, response.content
        assert filesystem_calls == []

    def test_live_progress_is_read_only_with_expired_machine(self, client, admin_user, crawl, snapshot):
        from datetime import timedelta

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Machine

        machine = Machine.current()
        old_modified_at = timezone.now() - timedelta(days=8)
        Machine.objects.filter(pk=machine.pk).update(modified_at=old_modified_at)
        machine_models.Machine._current = None
        client.force_login(admin_user)

        with CaptureQueriesContext(connection) as queries:
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200, response.content
        writes = [query["sql"] for query in queries if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))]
        assert writes == []
        machine.refresh_from_db()
        assert machine.modified_at == old_modified_at

    def test_collection_summary_reports_stored_sizes(self, client, admin_user, snapshot):
        import time
        from django.core.cache import caches

        cache = caches["progress"]
        from django.db.models import Count, Sum
        from archivebox.core.models import Snapshot

        Snapshot.objects.filter(pk=snapshot.pk).update(output_size=12345)
        expected = Snapshot.objects.aggregate(snapshots=Count("*"), bytes=Sum("output_size"))
        cache.delete_many(["progress-collection:all", "progress-collection:all:refresh"])
        client.force_login(admin_user)
        deadline = time.monotonic() + 5
        while True:
            response = client.get(reverse("live_progress"), {"collection": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            summary = response.json().get("collection")
            if summary is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert summary is not None
        assert summary["snapshots"] == expected["snapshots"]
        assert summary["bytes"] == expected["bytes"]
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        if connection.vendor == "sqlite":
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN QUERY PLAN SELECT COUNT(*), SUM(output_size) FROM core_snapshot")
                plan = " ".join(str(row) for row in cursor.fetchall())
            assert "COVERING INDEX" in plan, plan

        timings = []
        with CaptureQueriesContext(connection) as queries:
            for _ in range(20):
                start = time.perf_counter()
                response = client.get(reverse("live_progress"), {"collection": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
                timings.append((time.perf_counter() - start) * 1000)
                assert response.status_code == 200
                assert response.json()["collection"] == summary
        assert not any('AS "bytes"' in query["sql"] for query in queries)
        print(f"cached progress response: median={sorted(timings)[10]:.1f}ms max={max(timings):.1f}ms")

    def test_collection_refresh_is_not_starved_by_crawl_totals(self, client, admin_user, snapshot):
        from threading import current_thread

        from django.core.cache import caches
        from django.db.backends.signals import connection_created

        cache = caches["progress"]

        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.progressmonitor import collection

        Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.STARTED)
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED, output_size=12345)
        cache.clear()
        client.force_login(admin_user)

        # Hold the first real worker at its database connection so it cannot
        # release the shared refresh slot before the HTTP response arrives.
        connected, release = Event(), Event()
        workers = []

        def wait_for_response(**kwargs):
            worker = current_thread()
            if worker.name in {"collection-summary", "crawl-summary"}:
                workers.append(worker)
                connected.set()
                release.wait(timeout=10)

        connection_created.connect(wait_for_response)
        try:
            response = client.get(reverse("live_progress"), {"collection": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            assert response.json()["crawls_active"] == 1
            assert response.json()["collection"] is None
            assert connected.wait(timeout=5)
            assert [worker.name for worker in workers] == ["collection-summary"]
        finally:
            connection_created.disconnect(wait_for_response)
            release.set()
            for worker in workers:
                worker.join(timeout=5)
                assert not worker.is_alive()

        assert require(collection.collection_summary(admin_user, refresh=False))["bytes"] == 12345

    def test_collection_summary_is_scoped_to_staff_owner(self, client, snapshot):
        import time
        from django.core.cache import caches

        cache = caches["progress"]
        from archivebox.core.models import Snapshot

        # Owner transfers are queued for the storage worker. Use a separate
        # staff viewer so this check cannot race an unfinished transfer.
        viewer = user_manager().create_user(username="summary-viewer", is_staff=True)
        grant(viewer, "core.view_snapshot")
        Snapshot.objects.filter(pk=snapshot.pk).update(output_size=12345, config={"PERMISSIONS": "private"})
        cache.delete_many([f"progress-collection:{viewer.pk}", f"progress-collection:{viewer.pk}:refresh"])
        client.force_login(viewer)
        deadline = time.monotonic() + 5
        while True:
            response = client.get(reverse("live_progress"), {"collection": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            summary = response.json().get("collection")
            if summary is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert summary is not None
        assert summary["snapshots"] == 0
        assert summary["bytes"] == 0

    def test_live_progress_rejects_unauthenticated_unscoped_request(self, client):
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 403
        assert response.json() == {"error": "Permission denied"}
        assert b"orchestrator_running" not in response.content
        assert b"active_crawls" not in response.content
        assert b"traceback" not in response.content

    def test_admin_live_progress_path_does_not_bypass_admin_auth(self, client):
        response = client.get("/admin/live-progress/", HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code in (302, 403, 404)
        assert b"orchestrator_running" not in response.content
        assert b"active_crawls" not in response.content
        assert b"traceback" not in response.content

    @override_settings(DEBUG=False)
    def test_live_progress_error_response_hides_traceback_without_debug(self, client, admin_user, crawl):
        from archivebox.crawls.models import Crawl

        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.STARTED,
            config={"CRAWL_MAX_URLS": "not-an-integer"},
            retry_at=timezone.now(),
            modified_at=timezone.now(),
        )

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 500
        payload = response.json()
        assert "error" in payload
        assert "traceback" not in payload
        assert payload["active_crawls"] == []

    def test_live_progress_excludes_old_archiveresults_from_previous_snapshot_run(
        self,
        client,
        admin_user,
        crawl,
        snapshot,
        real_snapshot_hook_projection,
    ):
        from datetime import timedelta
        from archivebox.core.models import ArchiveResult
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot

        client.force_login(admin_user)

        now = timezone.now()
        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
            modified_at=now,
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(
            status=Snapshot.StatusChoices.STARTED,
            retry_at=None,
            downloaded_at=now - timedelta(minutes=1),
            modified_at=now,
        )

        old_process, finished_result = real_snapshot_hook_projection
        ArchiveResult.objects.filter(pk=finished_result.pk).update(
            start_ts=now - timedelta(hours=1, minutes=1),
            end_ts=now - timedelta(hours=1),
        )
        type(old_process).objects.filter(pk=old_process.pk).update(
            started_at=now - timedelta(hours=1, minutes=1),
            ended_at=now - timedelta(hours=1),
            modified_at=now - timedelta(hours=1),
        )
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="chrome",
            hook_name="on_Snapshot__11_chrome_wait",
            status=ArchiveResult.StatusChoices.QUEUED,
        )

        response = client.get("/progress.json", HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200, response.content
        payload = response.json()
        active_crawl = next(item for item in payload["active_crawls"] if item["id"] == str(crawl.pk))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.pk))
        plugin_names = [item["plugin"] for item in active_snapshot["all_plugins"]]
        assert plugin_names == ["chrome"]

    def test_live_progress_does_not_hide_active_snapshot_results_when_modified_at_moves(
        self,
        client,
        admin_user,
        crawl,
        snapshot,
        blocking_http_server,
    ):
        from datetime import timedelta
        from archivebox.core.models import ArchiveResult
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot
        from archivebox.workers.runner import run_due_snapshot

        client.force_login(admin_user)

        now = timezone.now()
        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
            modified_at=now,
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
            created_at=now - timedelta(hours=2),
            downloaded_at=None,
            url=blocking_http_server.url,
            config={"PLUGINS": "wget"},
        )
        snapshot.refresh_from_db()
        errors = []

        def run_snapshot():
            try:
                assert run_due_snapshot(snapshot, lock_seconds=60) is True
            except BaseException as err:
                errors.append(err)
            finally:
                blocking_http_server.request_started.set()

        runner = Thread(target=run_snapshot, name="archivebox-test-wget-runner")
        runner.start()
        try:
            blocking_http_server.request_started.wait()
            assert errors == []
            result = ArchiveResult.objects.get(snapshot=snapshot, plugin="wget")
            assert result.status == ArchiveResult.StatusChoices.STARTED
            Snapshot.objects.filter(pk=snapshot.pk).update(modified_at=timezone.now())

            response = client.get("/progress.json", HTTP_HOST=ADMIN_TEST_HOST)

            assert response.status_code == 200, response.content
            payload = response.json()
            active_crawl = next(item for item in payload["active_crawls"] if item["id"] == str(crawl.pk))
            active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.pk))
            plugin_names = [item["plugin"] for item in active_snapshot["all_plugins"]]
            assert plugin_names == ["wget"]
        finally:
            blocking_http_server.release_response.set()
            runner.join()

        assert errors == []
        result.refresh_from_db()
        assert result.status in (ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS)

    @pytest.mark.parametrize("keep_frames", [0, 1])
    def test_live_progress_keeps_still_browser_frame_while_screencast_runs(
        self,
        client,
        admin_user,
        crawl,
        snapshot,
        painted_http_server,
        cached_abxpkg_lib_dir,
        keep_frames,
        tmp_path,
    ):
        import hashlib
        import json
        import psutil
        import sys
        import time

        from archivebox.config.common import get_config
        from archivebox.machine.models import Process
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_snapshot

        # Provision the real browser before timing navigation; a cold Chromium
        # download is dependency setup, not part of the screencast assertion.
        resolve_abxpkg_chrome_env(cached_abxpkg_lib_dir)
        set_machine_config(TMP_DIR=str(tmp_path / "local-runtime"))

        now = timezone.now()
        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
            urls=painted_http_server.url,
            config={"PLUGINS": "chrome,chrome_screencast", "CHROME_ISOLATION": "snapshot"},
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
            url=painted_http_server.url,
            config={
                "PLUGINS": "chrome,chrome_screencast",
                "CHROME_HEADLESS": True,
                "CHROME_SANDBOX": False,
                "CHROME_ISOLATION": "snapshot",
                "CHROME_TIMEOUT": 90,
                "CHROME_PAGELOAD_TIMEOUT": 90,
                "CHROME_DELAY_AFTER_LOAD": 30,
                "CHROME_SCREENCAST_KEEP": keep_frames,
                "TIMEOUT": 90,
            },
        )
        snapshot.refresh_from_db()
        durable_dir = Path(snapshot.output_dir) / "chrome_screencast"
        snapshot_key = hashlib.sha256(os.path.abspath(snapshot.output_dir).encode()).hexdigest()
        frame = Path(get_config(snapshot=snapshot).TMP_DIR) / "chrome_screencast" / snapshot_key / "latest.jpg"
        errors = []

        def run_snapshot():
            try:
                assert run_due_snapshot(snapshot, lock_seconds=120) is True
            except BaseException as err:
                errors.append(err)

        runner = Thread(target=run_snapshot, name="archivebox-test-screencast-runner")
        runner.start()
        browser = None
        try:
            assert painted_http_server.request_started.wait(timeout=60)
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                assert errors == []
                assert not list(durable_dir.glob("*.jpg")), "Live frames must not churn durable archive storage"
                if browser is None and frame.is_file():
                    assert frame.read_bytes().startswith(b"\xff\xd8\xff")
                    process = Process.objects.get(pwd=str(durable_dir), status=Process.StatusChoices.RUNNING)
                    assert process.pid and process.started_at
                    writer = process.proc
                    assert writer is not None
                    assert any("chrome_screencast" in arg for arg in writer.cmdline())
                    # Pause Chrome so the live writer stops receiving fresh frames.
                    # Suspending the writer itself can block asyncio in waitpid on macOS.
                    pid = json.loads((Path(snapshot.output_dir) / "chrome/browser.json").read_text())["pid"]
                    browser = next(child for child in psutil.Process().children(recursive=True) if child.pid == pid)
                    browser.suspend()
                if frame.is_file() and time.time() - frame.stat().st_mtime > 16:
                    break
                time.sleep(0.1)
            assert frame.is_file()
            assert frame.read_bytes().startswith(b"\xff\xd8\xff")
            assert time.time() - frame.stat().st_mtime > 16
            client.force_login(admin_user)
            process_probes = []

            def observe(frame, event, arg):
                if event == "call" and "/psutil/" in frame.f_code.co_filename:
                    process_probes.append((frame.f_code.co_filename, frame.f_code.co_name))

            # cProfile observes other threads on Python 3.13, including the
            # runner's legitimate memory admission checks. Observe this request
            # thread only, without replacing any process API.
            previous_profile = sys.getprofile()
            sys.setprofile(observe)
            try:
                response = client.get("/progress.json", HTTP_HOST=ADMIN_TEST_HOST)
            finally:
                sys.setprofile(previous_profile)
            assert response.status_code == 200, response.content
            assert process_probes == []
            active_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
            assert active_crawl["screencast_url"].startswith(f"/api/v1/core/snapshot/{snapshot.pk}/screencast.jpg")
            active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.pk))
            assert active_snapshot["screencast_url"] == active_crawl["screencast_url"]
            scoped = client.get("/progress.json", {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST).json()
            assert scoped["screencasts"][0]["screencast_url"].split("?")[0] == active_crawl["screencast_url"].split("?")[0]
            image_response = client.get(active_crawl["screencast_url"], HTTP_HOST=ADMIN_TEST_HOST)
            assert image_response.status_code == 200
            assert b"".join(image_response.streaming_content) == frame.read_bytes()
        finally:
            try:
                if browser is not None and browser.is_running():
                    browser.resume()
            finally:
                runner.join(timeout=120)
        assert not runner.is_alive()
        assert errors == []
        assert not frame.exists()
        assert not list(frame.parent.glob("*.jpg"))
        assert not (durable_dir / "latest.jpg").exists()
        kept_frames = list(durable_dir.glob("frame-*.jpg"))
        assert len(kept_frames) == keep_frames
        assert all(saved.read_bytes().startswith(b"\xff\xd8\xff") for saved in kept_frames)
        for saved in kept_frames:
            from archivebox.core.routes_util import build_snapshot_url
            from urllib.parse import urlsplit

            saved_url = urlsplit(build_snapshot_url(str(snapshot.pk), f"chrome_screencast/{saved.name}"))
            response = client.get(saved_url.path, HTTP_HOST=saved_url.netloc)
            assert response.status_code == 200
            assert b"".join(response.streaming_content) == saved.read_bytes()

    def test_live_progress_keeps_concurrent_snapshot_frames_separate(
        self,
        fresh_memory_history,
        client,
        live_server,
        browser_runtime,
        admin_user,
        crawl,
        painted_http_server,
        cached_abxpkg_lib_dir,
        tmp_path,
    ):
        import hashlib
        from concurrent.futures import ThreadPoolExecutor

        from django.db import connections
        from PIL import Image
        from playwright.sync_api import expect, sync_playwright
        from urllib.parse import urlsplit

        from archivebox.config.common import get_config
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, Process
        from archivebox.workers.runner import run_crawl

        resolve_abxpkg_chrome_env(cached_abxpkg_lib_dir)
        machine = Machine.current()
        port = urlsplit(live_server.url).port
        machine.config = {
            **(machine.config or {}),
            "TMP_DIR": str(tmp_path / "local-runtime"),
            "BASE_URL": f"http://archivebox.localhost:{port}",
        }
        machine.save(update_fields=["config"])
        config = {
            "PLUGINS": "chrome,chrome_screencast",
            "CHROME_HEADLESS": True,
            "CHROME_SANDBOX": False,
            "CHROME_ISOLATION": "snapshot",
            "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2,
            "CHROME_TIMEOUT": 90,
            "CHROME_PAGELOAD_TIMEOUT": 90,
            "CHROME_WAIT_FOR": "load",
            "CHROME_SCREENCAST_KEEP": 0,
            "TIMEOUT": 90,
        }
        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED, retry_at=timezone.now(), config=config)
        # Breadth-first crawls serialize URLs on a host. Reach the same
        # HTTP barrier via two hosts so both real Chrome tabs can paint.
        urls = [painted_http_server.url] * 2 + [painted_http_server.url.replace("127.0.0.1", "localhost")]
        previous = Snapshot.objects.create(crawl=crawl, url=f"{urls[0]}?previous", status=Snapshot.StatusChoices.SEALED)
        save_favicon(previous, "allauth/github.svg")
        snapshots = [
            Snapshot.objects.create(
                crawl=crawl,
                url=f"{url}?capture={index}",
                config=config,
                retry_at=timezone.now(),
            )
            for index, url in enumerate(urls)
        ]
        frames = [
            get_config(snapshot=snapshot).TMP_DIR
            / "chrome_screencast"
            / hashlib.sha256(os.path.abspath(snapshot.output_dir).encode()).hexdigest()
            / "latest.jpg"
            for snapshot in snapshots
        ]
        errors = []

        def run_snapshots():
            try:
                # Parallel admission can start two URLs even with fresh memory
                # history. Finish the same-host warmup before either browser
                # can block waiting for its sibling at the HTTP barrier.
                run_crawl(str(crawl.pk), snapshot_ids=[str(snapshots[0].pk)])
                snapshots[0].refresh_from_db()
                assert snapshots[0].status == Snapshot.StatusChoices.SEALED
                run_crawl(str(crawl.pk), snapshot_ids=[str(item.pk) for item in snapshots[1:]])
            except BaseException as err:
                errors.append(err)

        runner = Thread(target=run_snapshots)
        runner.start()
        writers = []
        try:
            deadline = time.monotonic() + 90
            active = list(zip(snapshots[1:], frames[1:], strict=True))

            def both_captures_are_waiting():
                if not all(event.is_set() for event in painted_http_server.pending_images) or not all(
                    frame.is_file() for _, frame in active
                ):
                    return False
                with Image.open(frames[2]) as painted:
                    return any(low != high for low, high in (band.getextrema() for band in painted.split()))

            while time.monotonic() < deadline and not both_captures_are_waiting():
                assert not errors, errors
                time.sleep(0.1)
            assert both_captures_are_waiting()
            # The HTTP barrier holds two static surfaces. Keep both writers
            # running: stopping a subprocess can block asyncio's child watcher
            # in waitpid on macOS until that subprocess exits.
            for snapshot, frame in active:
                process = Process.objects.get(
                    pwd=str(Path(snapshot.output_dir) / "chrome_screencast"),
                    status=Process.StatusChoices.RUNNING,
                )
                assert process.pid and process.started_at
                writer = process.proc
                assert writer is not None
                assert any("chrome_screencast" in arg for arg in writer.cmdline())
                writers.append(writer)
            assert len({writer.pid for writer in writers}) == 2
            expected = {frame: frame.read_bytes() for _, frame in active}
            assert all(data.startswith(b"\xff\xd8\xff") for data in expected.values())
            assert len(set(expected.values())) == 2
            client.force_login(admin_user)
            response = client.get("/progress.json", HTTP_HOST=f"admin.archivebox.localhost:{port}")
            assert response.status_code == 200, response.content
            active_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
            # Queued rows use the public progress API's compact list form.
            rows = {item["id"]: item for item in active_crawl["active_snapshots"] if isinstance(item, dict)}
            urls = []
            for snapshot, frame in active:
                assert rows[str(snapshot.pk)]["status"] == "started"
                url = rows[str(snapshot.pk)]["screencast_url"]
                assert url.split("?")[0] == f"/api/v1/core/snapshot/{snapshot.pk}/screencast.jpg"
                image = client.get(url, HTTP_HOST=f"admin.archivebox.localhost:{port}")
                assert image.status_code == 200
                assert b"".join(image.streaming_content) == expected[frame] == frame.read_bytes()
                urls.append(url)
            assert all(writer.is_running() for writer in writers)
            assert len(set(urls)) == 2
            assert active_crawl["screencast_url"] in urls
            # Both tabs have frames, but neither has completed navigation.
            # Even a busy collection needs an initial frame before screenshots exist.
            busy = client.get(
                "/progress.json",
                {"screenshots": "1", "expanded_crawl": ""},
                HTTP_HOST=f"admin.archivebox.localhost:{port}",
            ).json()
            assert {tab["id"]: tab["screencast_url"].split("?")[0] for tab in busy["screencasts"]} == {
                str(snapshot.pk): rows[str(snapshot.pk)]["screencast_url"].split("?")[0] for snapshot, _ in active
            }
            with Image.open(frames[1]) as blank:
                assert all(low == high for low, high in (band.getextrema() for band in blank.split()))

            def finish_icon():
                try:
                    save_favicon(snapshots[1])
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as writer_pool, sync_playwright() as playwright:
                browser = playwright.chromium.launch(
                    executable_path=str(browser_runtime["chrome_binary"]),
                    args=browser_runtime["chrome_args"],
                )
                page = browser.new_page(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
                page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
                page.locator("#id_username").fill(admin_user.username)
                page.locator("#id_password").fill("testpassword")
                page.locator('input[type="submit"]').click()
                toggle = page.locator("#progress-collapse")
                if toggle.get_attribute("aria-expanded") == "false":
                    toggle.click()
                pane = page.locator("#screencast-panel")
                expect(pane.locator(".viewport img")).to_be_visible()
                expect(pane.locator(".omnibox")).to_have_text(snapshots[2].url)
                assert str(snapshots[2].pk) in require(pane.locator(".viewport img").get_attribute("src"))
                # Before navigation finishes, only the first host has an archived icon.
                first_tab = pane.locator(f'.tab[data-target-id="{snapshots[1].pk}"]')
                second_tab = pane.locator(f'.tab[data-target-id="{snapshots[2].pk}"]')
                expect(first_tab.locator("img")).to_be_visible()
                expect(first_tab.locator("img")).to_have_js_property("naturalWidth", 256)
                expect(second_tab.locator("svg")).to_be_visible()
                page.locator(".navbar-user-menu summary").click()
                page.get_by_role("switch", name="Dark mode").click()
                page.keyboard.press("Escape")
                # Both curved corners must meet the toolbar without a white seam.
                surface = "rgb(30, 30, 30)"
                expect(pane.locator(".toolbar")).to_have_css("background-color", surface)
                expect(second_tab).to_have_css("background-color", surface)
                for side in ("::before", "::after"):
                    assert surface in second_tab.evaluate("(tab, side) => getComputedStyle(tab, side).backgroundImage", side)
                pane.screenshot(path=str(tmp_path / "dark-tabs.png"))
                writer_pool.submit(finish_icon).result(timeout=10)
                expect(first_tab.locator("img")).to_have_attribute("src", re.compile(f"/{snapshots[1].pk}/preview/favicon/"))
                # An explicit choice on the left wins even while this tab's
                # first frame is blank and a sibling is already painting.
                tree = page.locator("#crawl-tree")
                tree.locator(f'[data-snapshot-id="{snapshots[1].pk}"] .snapshot-toggle').click()
                expect(first_tab).to_have_attribute("aria-selected", "true")
                expect(pane.locator(".omnibox")).to_have_text(snapshots[1].url)
                tree.locator(f'[data-snapshot-id="{snapshots[2].pk}"] .snapshot-toggle').click()
                expect(second_tab).to_have_attribute("aria-selected", "true")
                expect(pane.locator(".omnibox")).to_have_text(snapshots[2].url)
                expect(pane.locator(".viewport img")).to_have_attribute("src", re.compile(str(snapshots[2].pk)))
                tree.locator(".crawl-toggle").click()
                pane.locator(".preview-tab:visible .close-preview").first.click()
                pane.locator(".preview-tab:visible .close-preview").click()
                expect(pane.locator(".preview-tab:visible")).to_have_count(0)
                pause = pane.get_by_role("button", name="Pause snapshot")
                expect(pause).to_be_disabled()
                tree.locator(".crawl-title-link").click()
                expect(tree.locator(".crawl-toggle")).to_have_attribute("aria-expanded", "true")
                expect(pane.locator('.preview-tab:visible [aria-selected="true"]')).to_have_count(1)
                # Both captures are still blocked in Chrome. Only the selected
                # snapshot's hooks should stop before the server releases them.
                pane.locator("select").select_option(str(snapshots[2].pk))
                pane.locator("select").select_option(str(snapshots[1].pk))
                expect(first_tab).to_have_attribute("aria-selected", "true")
                expect(pause).to_be_enabled()
                with page.expect_response(lambda response: response.request.method == "PATCH") as patch:
                    pause.click()
                assert urlsplit(patch.value.url).path == f"/api/v1/core/snapshot/{snapshots[1].pk}"
                assert patch.value.request.post_data_json == {"action": "pause"}
                assert patch.value.ok and patch.value.json()["status"] == "paused"
                expect(first_tab).to_have_count(0)
                expect(second_tab).to_have_attribute("aria-selected", "true")
                expect(pause).to_be_enabled()
                writers[0].wait(timeout=10)
                assert writers[1].is_running()
                browser.close()
        finally:
            painted_http_server.release_images.set()
            runner.join(timeout=120)
        assert not runner.is_alive()
        assert not errors, errors
        assert not any(frame.exists() for frame in frames)
        snapshots[1].refresh_from_db()
        snapshots[2].refresh_from_db()
        assert snapshots[1].status == Snapshot.StatusChoices.PAUSED
        assert snapshots[2].status == Snapshot.StatusChoices.SEALED
        crawl.refresh_from_db()
        assert crawl.status != Crawl.StatusChoices.PAUSED

    def test_live_progress_hides_finished_cancelled_crawl(self, client, admin_user, crawl, snapshot):
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
            modified_at=now,
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(
            status=Snapshot.StatusChoices.SEALED,
            retry_at=None,
            downloaded_at=None,
            modified_at=now,
        )
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="singlefile",
            hook_name="on_Snapshot__50_singlefile",
            status=ArchiveResult.StatusChoices.QUEUED,
        )

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        assert payload["active_crawls"] == []
        assert payload["downloads_queued"] == 0
        assert payload["crawls_active"] == 0
        assert payload["archiveresults_queued"] == 1
        assert "crawls_started" not in payload
        assert "crawls_pending" not in payload
        assert "downloads_started" not in payload
        assert "downloads_pending" not in payload

    def test_live_progress_scope_accepts_compact_and_dashed_snapshot_ids(self, client, admin_user, snapshot):
        from archivebox.core.models import Snapshot

        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED)
        compact_id = str(snapshot.id).replace("-", "")
        dashed_id = str(uuid.UUID(hex=compact_id))

        client.force_login(admin_user)
        for snapshot_id in (compact_id, dashed_id):
            response = client.get(reverse("live_progress"), {"snapshot_id": snapshot_id}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            payload = response.json()
            assert payload["scope"]["snapshot_id"] == compact_id
            assert payload["active_crawls"]

    def test_public_snapshot_progress_does_not_leak_private_crawl_details(self, client, admin_user):
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.personas.models import Persona

        persona = Persona.objects.create(name="private-work-login")
        crawl = Crawl.objects.create(
            urls="https://private-seed.example/inbox?token=seed-secret\nhttps://public-page.example/",
            tags_str="private-crawl-tag",
            created_by=admin_user,
            persona=persona,
            status=Crawl.StatusChoices.STARTED,
            config={"PERMISSIONS": "private"},
        )
        snapshot = Snapshot.objects.create(
            url="https://public-page.example/",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(config={"PERMISSIONS": "public"})

        response = client.get(reverse("live_progress"), {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["is_admin"] is False
        scoped = payload["active_crawls"][0]
        assert [item["id"] for item in scoped["active_snapshots"]] == [str(snapshot.pk).replace("-", "")]
        assert scoped["label"] == "https://public-page.example/"
        assert "domains" not in scoped and "source" not in scoped
        body = response.content.decode()
        for private_value in (
            "private-seed.example",
            "seed-secret",
            "private-crawl-tag",
            "private-work-login",
            f"/admin/personas/persona/{persona.pk}",
        ):
            assert private_value not in body, private_value

        client.force_login(admin_user)
        admin_scoped = client.get(reverse("live_progress"), {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST).json()[
            "active_crawls"
        ][0]
        assert admin_scoped["urls_preview"].startswith("https://private-seed.example/")
        assert admin_scoped["tags"] == ["private-crawl-tag"]
        assert admin_scoped["persona"] == "private-work-login"

    def test_live_progress_scope_accepts_compact_and_dashed_crawl_ids(self, client, admin_user, crawl):
        compact_id = str(crawl.id).replace("-", "")
        dashed_id = str(uuid.UUID(hex=compact_id))

        client.force_login(admin_user)
        for crawl_id in (compact_id, dashed_id):
            response = client.get(reverse("live_progress"), {"crawl_id": crawl_id}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            payload = response.json()
            assert payload["scope"]["crawl_id"] == compact_id
            assert payload["active_crawls"]

    def test_live_progress_shows_old_paused_crawl_with_due_snapshot_work(self, client, admin_user, crawl, snapshot):
        from datetime import timedelta
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot

        old_timestamp = timezone.now() - timedelta(days=2)
        Crawl.objects.filter(pk=crawl.pk).update(
            status=Crawl.StatusChoices.PAUSED,
            created_at=old_timestamp,
            modified_at=old_timestamp,
            retry_at=None,
        )
        Snapshot.objects.filter(pk=snapshot.pk).update(
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=timezone.now(),
            modified_at=timezone.now(),
        )

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200, response.content
        payload = response.json()
        active_crawl = next(item for item in payload["active_crawls"] if item["id"] == str(crawl.pk))
        assert active_crawl["status"] == Crawl.StatusChoices.PAUSED
        assert active_crawl["pending_snapshots"] == 1
        from archivebox.core.routes_util import domain_favicon_url

        assert active_crawl["active_snapshots"] == [
            [
                str(snapshot.pk),
                "https://example.com",
                snapshot.title or "",
                "queued",
                None,
                domain_favicon_url(snapshot.url),
            ],
        ]

    def test_live_progress_reports_real_orchestrator_process_running(
        self,
        client,
        admin_user,
        initialized_archive,
    ):
        import cProfile

        import archivebox.machine.models as machine_models
        import psutil
        from archivebox.machine.models import Machine, Process

        machine_models.Machine._current = None
        cmd = ["archivebox", "manage", "shell"]
        popen = run_archivebox_cmd(
            ["manage", "shell"],
            cwd=initialized_archive,
            env=cli_env(live=True),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            capture_output=False,
            wait=False,
        )
        try:
            os_process = psutil.Process(popen.pid)
            Process.objects.create(
                machine=Machine.current(),
                process_type=Process.TypeChoices.ORCHESTRATOR,
                status=Process.StatusChoices.RUNNING,
                pid=popen.pid,
                cmd=cmd,
                env={},
                started_at=datetime.fromtimestamp(os_process.create_time(), tz=dt_timezone.utc),
            )

            client.force_login(admin_user)
            # Bound liveness work to the one runner candidate, not historical
            # Process rows or each hook in the collection.
            profile = cProfile.Profile()
            with profile:
                response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

            assert response.status_code == 200
            payload = response.json()
            assert payload["orchestrator_running"] is True
            assert payload["orchestrator_pid"] == popen.pid
            process_probes = [
                stats[0]
                for (source, _line, function), stats in profile_stats(profile).items()
                if source.endswith("django_machine_process/models.py") and function == "proc"
            ]
            assert process_probes == [1]
        finally:
            assert popen.stdin is not None
            popen.stdin.close()
            popen.wait(timeout=20)

        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert response.json()["orchestrator_running"] is False
        assert response.json()["orchestrator_pid"] is None
        assert Process.objects.filter(pid=popen.pid, status=Process.StatusChoices.RUNNING).exists(), (
            "A GET must not rewrite process history"
        )

    def test_live_progress_does_not_count_interrupted_results_as_active_downloads(
        self,
        client,
        admin_user,
        snapshot,
        real_snapshot_hook_projection,
    ):
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Process

        process, result = real_snapshot_hook_projection
        assert process.status == Process.StatusChoices.EXITED
        assert process.exit_code == 0
        # Recovery preserves the old result projection and queues a fresh
        # capture; the completed process is no longer an active download.
        result.status = ArchiveResult.StatusChoices.STARTED
        result.end_ts = None
        result.save(update_fields=["status", "end_ts"])
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.QUEUED)
        Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.STARTED)
        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert response.json()["downloads_active"] == 0
        result.refresh_from_db()
        assert result.status == ArchiveResult.StatusChoices.STARTED
        assert result.end_ts is None

    def test_live_progress_ignores_unscoped_running_processes_when_no_crawls(
        self,
        client,
        admin_user,
        real_unscoped_hook_process,
    ):
        import os
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        process = real_unscoped_hook_process
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.ended_at = None
        process.save(update_fields=["status", "pid", "ended_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        assert payload["active_crawls"] == []
        assert payload["total_workers"] == 0

    def test_live_progress_does_not_clean_stale_running_processes(self, client, admin_user, real_unscoped_hook_process):
        from datetime import timedelta
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        proc = real_unscoped_hook_process
        proc.status = Process.StatusChoices.RUNNING
        proc.pid = 999999
        proc.started_at = timezone.now() - timedelta(days=2)
        proc.ended_at = None
        proc.save(update_fields=["status", "pid", "started_at", "ended_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        proc.refresh_from_db()
        assert proc.status == Process.StatusChoices.RUNNING
        assert proc.ended_at is None
        assert response.json()["total_workers"] == 0

    def test_live_progress_routes_crawl_process_rows_to_crawl_setup(
        self,
        client,
        admin_user,
        snapshot,
        real_crawl_setup_process,
    ):
        import os
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        pid = os.getpid()
        process = real_crawl_setup_process
        process.status = Process.StatusChoices.RUNNING
        process.pid = pid
        process.ended_at = None
        process.save(update_fields=["status", "pid", "ended_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        active_crawl = next(crawl for crawl in payload["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        setup_entry = next(item for item in active_crawl["setup_plugins"] if item["source"] == "process")
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        assert setup_entry["label"] == "chrome kill zombies"
        assert setup_entry["status"] == "started"
        assert active_crawl["worker_pid"] == pid
        assert active_snapshot["all_plugins"] == []

    def test_live_progress_uses_snapshot_process_rows_before_archiveresults(
        self,
        client,
        admin_user,
        snapshot,
        snapshot_hook_without_result,
    ):
        import os
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        pid = os.getpid()
        process = snapshot_hook_without_result
        process.status = Process.StatusChoices.RUNNING
        process.pid = pid
        process.ended_at = None
        process.save(update_fields=["status", "pid", "ended_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        active_crawl = next(crawl for crawl in payload["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        assert active_snapshot["all_plugins"][0]["source"] == "process"
        assert active_snapshot["all_plugins"][0]["label"] == "hashes"
        assert active_snapshot["all_plugins"][0]["status"] == "started"
        assert active_snapshot["worker_pid"] == pid

    def test_live_progress_renders_queued_snapshot_whose_hooks_already_spawned(
        self,
        client,
        admin_user,
        snapshot,
        snapshot_hook_without_result,
    ):
        # The runner spawns hooks before the DB row leaves QUEUED. Such a row
        # takes the full payload path, so the compact queued query must still
        # carry every column its view_url needs (fs_version, timestamp, dates).
        import os
        import archivebox.machine.models as machine_models
        from django.utils import timezone
        from archivebox.core.models import Snapshot
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        process = snapshot_hook_without_result
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.ended_at = None
        process.save(update_fields=["status", "pid", "ended_at"])
        Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.QUEUED, retry_at=timezone.now())

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200, response.content[:300]
        active_crawl = next(crawl for crawl in response.json()["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        assert active_snapshot["status"] == Snapshot.StatusChoices.QUEUED
        assert str(snapshot.id).replace("-", "")[-12:] in active_snapshot["view_url"]
        assert active_snapshot["all_plugins"][0]["label"] == "hashes"

    def test_live_progress_filters_process_query_to_displayed_crawls_without_hiding_older_live_hooks(
        self,
        client,
        admin_user,
        snapshot,
        snapshot_hook_without_result,
        real_unscoped_hook_process,
    ):
        import os
        from datetime import timedelta

        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        process = snapshot_hook_without_result
        machine_models.Machine._current = process.machine
        old_started_at = timezone.now() - timedelta(hours=1)
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.started_at = old_started_at
        process.ended_at = None
        process.save(update_fields=["status", "pid", "started_at", "ended_at", "modified_at"])
        Process.objects.filter(pk=process.pk).update(modified_at=old_started_at)

        unrelated = real_unscoped_hook_process
        unrelated.status = Process.StatusChoices.RUNNING
        unrelated.pid = os.getpid()
        unrelated.ended_at = None
        unrelated.save(update_fields=["status", "pid", "ended_at", "modified_at"])
        client.force_login(admin_user)
        with CaptureQueriesContext(connection) as queries:
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        active_crawl = next(crawl for crawl in payload["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        assert active_snapshot["worker_pid"] == os.getpid()
        assert payload["total_workers"] == 1

        running_process_sql = next(
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "machine_process"' in query["sql"]
            and '"machine_process"."process_type" IN' in query["sql"]
            and '"machine_process"."status" = \'running\'' in query["sql"]
        )
        assert '"machine_process"."pwd" REGEXP' in running_process_sql
        assert str(snapshot.id) in running_process_sql
        assert str(unrelated.pk) not in running_process_sql

        # Breadth-first admission can park more URLs than fit in the tree.
        # Newer leases must not evict the page that is actually capturing.
        from archivebox.core.models import Snapshot

        for i in range(24):
            Snapshot.objects.create(crawl=snapshot.crawl, url=f"https://archivebox.io/{i}", status="started")
        expanded = client.get(reverse("live_progress"), {"expanded_crawl": str(snapshot.crawl_id)}, HTTP_HOST=ADMIN_TEST_HOST).json()
        active_crawl = next(item for item in expanded["active_crawls"] if item["id"] == str(snapshot.crawl_id))
        assert active_crawl["active_snapshots_count"] == 1
        assert len(active_crawl["active_snapshots"]) == 20
        assert active_crawl["active_snapshots"][0]["id"] == str(snapshot.pk)
        assert active_crawl["active_snapshots"][0]["worker_state"] == "running"

        visible = [item["id"] for item in active_crawl["active_snapshots"]]
        parked = Snapshot.objects.filter(crawl=snapshot.crawl).exclude(pk__in=visible).first()
        assert parked is not None
        Snapshot.objects.filter(pk=parked.pk).update(modified_at=timezone.now())
        updated = client.get(reverse("live_progress"), {"expanded_crawl": str(snapshot.crawl_id)}, HTTP_HOST=ADMIN_TEST_HOST).json()
        refreshed = next(item for item in updated["active_crawls"] if item["id"] == str(snapshot.crawl_id))
        assert [item["id"] for item in refreshed["active_snapshots"]] == visible

    def test_live_progress_keeps_started_snapshots_in_a_stable_order_while_heartbeats_move_modified_at(
        self,
        client,
        admin_user,
        crawl,
        snapshot,
    ):
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        # The runner heartbeats modified_at on every capture it works on, so
        # ordering by it swapped the displayed snapshots (and all their hook
        # badges) back and forth between polls.
        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        second = Snapshot.objects.create(url="https://example.org", crawl=crawl, status=Snapshot.StatusChoices.STARTED)
        client.force_login(admin_user)

        def displayed_order():
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            active_crawl = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
            return [item["id"] if isinstance(item, dict) else item[0] for item in active_crawl["active_snapshots"]]

        expected = [str(snapshot.pk).replace("-", ""), str(second.pk).replace("-", "")]
        for heartbeat in (snapshot, second, snapshot):
            Snapshot.objects.filter(pk=heartbeat.pk).update(modified_at=timezone.now())
            assert displayed_order() == expected

    def test_live_progress_merges_process_rows_with_archiveresults_when_present(
        self,
        client,
        admin_user,
        snapshot,
        real_snapshot_hook_projection,
        real_second_snapshot_hook_process,
    ):
        import os
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        _, result = real_snapshot_hook_projection
        process = real_second_snapshot_hook_process
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.exit_code = None
        process.started_at = timezone.now()
        process.ended_at = None
        process.save(update_fields=["status", "pid", "exit_code", "started_at", "ended_at", "modified_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        active_crawl = next(crawl for crawl in payload["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        sources = {item["source"] for item in active_snapshot["all_plugins"]}
        plugins = {item["plugin"] for item in active_snapshot["all_plugins"]}
        assert sources == {"archiveresult", "process"}
        assert result.plugin in plugins
        assert "parse_txt_urls" in plugins

    def test_live_progress_reports_hook_durations_for_badge_widths(
        self,
        client,
        admin_user,
        snapshot,
        real_snapshot_hook_projection,
        real_second_snapshot_hook_process,
    ):
        import os
        from datetime import timedelta

        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        # The live UI sizes each hook badge by its duration: finished hooks
        # need their real run span, running ones their start to grow from.
        machine_models.Machine._current = None
        _, result = real_snapshot_hook_projection
        result.refresh_from_db()
        assert result.start_ts is not None and result.end_ts is not None
        process = real_second_snapshot_hook_process
        running_started_at = timezone.now() - timedelta(seconds=42)
        # The capture began before its longest-running hook did.
        type(snapshot).objects.filter(pk=snapshot.pk).update(created_at=running_started_at - timedelta(minutes=1))
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.exit_code = None
        process.started_at = running_started_at
        process.ended_at = None
        process.save(update_fields=["status", "pid", "exit_code", "started_at", "ended_at", "modified_at"])

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        active_crawl = next(crawl for crawl in response.json()["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        finished = next(item for item in active_snapshot["all_plugins"] if item["id"] == str(result.id))
        running = next(item for item in active_snapshot["all_plugins"] if item["source"] == "process")
        assert finished["status"] == result.status
        assert finished["elapsed"] == round((result.end_ts - result.start_ts).total_seconds(), 1)
        assert "started_at" not in finished
        assert running["status"] == "started"
        assert running["started_at"] == running_started_at.isoformat()
        assert "elapsed" not in running

    def test_live_progress_hook_labels_omit_run_mode_markers(self):
        import abx_plugins.plugins

        from archivebox.progressmonitor.views import _hook_details

        # Badge labels name the hook; .finite/.daemon/.bg only say how it runs.
        plugins_dir = files(abx_plugins.plugins)
        hook_names = sorted(
            hook.name
            for plugin_dir in plugins_dir.iterdir()
            if plugin_dir.is_dir()
            for hook in plugin_dir.iterdir()
            if hook.name.startswith("on_") and any(marker in hook.name for marker in (".finite.", ".daemon.", ".bg."))
        )
        assert "on_Snapshot__01_chrome_tab.daemon.bg.js" in hook_names
        labels = {name: _hook_details(name, plugin="hook")[1] for name in hook_names}
        assert labels["on_Snapshot__01_chrome_tab.daemon.bg.js"] == "chrome tab"
        assert labels["on_Snapshot__00_archivedotorg.finite.bg.py"] == "archivedotorg"
        assert [label for label in labels.values() if any(marker in label for marker in ("finite", "daemon", ".bg"))] == []

    def test_live_progress_hook_badges_keep_their_cells_and_only_grow(
        self,
        snapshot,
        live_server,
        browser_runtime,
        real_second_snapshot_hook_process,
    ):
        import os
        from datetime import timedelta
        from urllib.parse import urlsplit

        from playwright.sync_api import sync_playwright

        import archivebox.machine.models as machine_models
        from archivebox.core.models import ArchiveResult
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        port = urlsplit(live_server.url).port
        set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
        started_at = timezone.now() - timedelta(seconds=10)
        from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

        # The capture remains owned between hooks. Without a live lease, the
        # last hook's exit correctly moves this row to the interrupted queue.
        type(snapshot).objects.filter(pk=snapshot.pk).update(
            permissions="public",
            created_at=started_at - timedelta(minutes=1),
            retry_at=timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
        )
        process = real_second_snapshot_hook_process
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.exit_code = None
        process.started_at = started_at
        process.ended_at = None
        process.save(update_fields=["status", "pid", "exit_code", "started_at", "ended_at", "modified_at"])
        # The runner's ProcessStartedEvent projection: a started row for the hook.
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="parse_txt_urls",
            hook_name="on_Snapshot__71_parse_txt_urls.py",
            status=ArchiveResult.StatusChoices.STARTED,
            start_ts=started_at,
            process=process,
        )
        Path(snapshot.output_dir).mkdir(parents=True, exist_ok=True)

        def outside_event_loop(write):
            # Sync Playwright runs an event loop on this thread and Django
            # refuses ORM calls there, so make the real DB writes from another.
            errors = []

            def run():
                try:
                    write()
                except BaseException as err:
                    errors.append(err)

            writer = Thread(target=run)
            writer.start()
            writer.join()
            assert errors == []

        # Every frame, record each badge's cell (layout box within its list) and
        # its rendered duration bar, keyed by label, so animated transitions and
        # instant re-renders are both observed. A badge must keep its cell and
        # its bar must never shrink.
        record_badges = """
            window.badgeProblems = [];
            const seen = new Map();
            const sample = () => {
                document.querySelectorAll('#progress-monitor .extractor-badge').forEach((badge) => {
                    const label = badge.querySelector('.badge-label')?.textContent || '';
                    const list = badge.closest('.extractor-list');
                    const cell = {x: badge.offsetLeft - list.offsetLeft, y: badge.offsetTop - list.offsetTop, w: badge.offsetWidth};
                    const bar = badge.querySelector('.badge-bar').getBoundingClientRect().width;
                    const prev = seen.get(label);
                    if (prev && (prev.x !== cell.x || prev.y !== cell.y || prev.w !== cell.w)) {
                        window.badgeProblems.push(`${label} moved: ${JSON.stringify(prev.cell)} -> ${JSON.stringify(cell)}`);
                    }
                    if (prev && bar < prev.bar - 0.5) window.badgeProblems.push(`${label} bar shrank: ${prev.bar}px -> ${bar}px`);
                    seen.set(label, {...cell, cell, bar: Math.max(bar, prev ? prev.bar : 0)});
                });
                requestAnimationFrame(sample);
            };
            requestAnimationFrame(sample);
        """
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(browser_runtime["chrome_binary"]),
                args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
            )
            page = browser.new_page()
            page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}")
            running = page.locator("#progress-monitor .extractor-badge.started")
            running.wait_for()
            page.evaluate(record_badges)
            page.wait_for_timeout(1500)

            # A newly queued hook sorts alphabetically before the running one; it
            # is appended after it instead of displacing the running hook's cell.
            outside_event_loop(
                lambda: ArchiveResult.objects.create(
                    snapshot=snapshot,
                    plugin="chrome",
                    hook_name="on_Snapshot__11_chrome_wait",
                    status=ArchiveResult.StatusChoices.QUEUED,
                ),
            )
            queued_icon = page.locator("#progress-monitor .extractor-badge.queued .badge-icon")
            queued_icon.wait_for()
            from archivebox.plugins.discovery import get_plugin_icon

            assert queued_icon.evaluate(
                """(node, markup) => {
                const expected = document.createElement('span');
                expected.innerHTML = markup;
                return node.innerHTML === expected.innerHTML;
            }""",
                get_plugin_icon("chrome"),
            )
            page.wait_for_timeout(1500)
            labels = page.locator("#progress-monitor .extractor-badge .badge-label")
            assert labels.all_text_contents() == ["parse txt urls", "chrome wait"]
            # A hidden label still has text, but leaves only the elapsed time on the page.
            assert all(label.is_visible() for label in labels.all())

            # The completion is recorded after the hook already exited, as it is
            # when the bus event lands after the browser's last extrapolation.
            process.status = Process.StatusChoices.EXITED
            process.exit_code = 0
            process.ended_at = timezone.now() - timedelta(seconds=3)
            result.status = ArchiveResult.StatusChoices.SUCCEEDED
            result.end_ts = process.ended_at

            def finish():
                process.save(update_fields=["status", "exit_code", "ended_at", "modified_at"])
                result.save(update_fields=["status", "end_ts", "modified_at"])

            outside_event_loop(finish)
            page.locator("#progress-monitor .extractor-badge.succeeded").wait_for()
            page.wait_for_timeout(1500)

            assert page.evaluate("window.badgeProblems") == []
            browser.close()

    def test_live_progress_omits_pid_for_exited_process_rows(
        self,
        client,
        admin_user,
        snapshot,
        real_second_snapshot_hook_process,
    ):
        import archivebox.machine.models as machine_models
        from archivebox.machine.models import Process

        machine_models.Machine._current = None
        process = real_second_snapshot_hook_process
        assert process.status == Process.StatusChoices.EXITED
        assert process.exit_code == 0
        type(snapshot).objects.filter(pk=snapshot.pk).update(downloaded_at=process.started_at + timedelta(seconds=1))

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)

        assert response.status_code == 200
        payload = response.json()
        active_crawl = next(crawl for crawl in payload["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
        active_snapshot = next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        process_entry = next(item for item in active_snapshot["all_plugins"] if item["source"] == "process")
        assert process_entry["status"] == "succeeded"
        assert "pid" not in process_entry

    def test_live_progress_drops_previous_runner_hooks_on_restart(self, client, admin_user, snapshot, real_snapshot_hook_projection):
        from archivebox.machine.models import Process

        hook, result = real_snapshot_hook_projection
        runner = Process.objects.create(
            machine=hook.machine,
            process_type=Process.TypeChoices.ORCHESTRATOR,
            status=Process.StatusChoices.EXITED,
            started_at=hook.started_at,
            ended_at=hook.ended_at,
            pid=hook.pid,
            cmd=["archivebox", "run"],
        )
        Process.objects.filter(pk=hook.pk).update(parent=runner)
        client.force_login(admin_user)
        data = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        crawl = next(item for item in data["active_crawls"] if item["id"] == str(snapshot.crawl_id))
        row = next(item for item in crawl["active_snapshots"] if item["id"] == str(snapshot.id))
        assert str(hook.id) not in {item["process_id"] for item in row["all_plugins"]}
        assert snapshot.archiveresult_set.filter(pk=result.pk).exists()

    def test_live_progress_times_current_attempt_and_shows_interrupted_capture_waiting(
        self,
        client,
        admin_user,
        snapshot,
        real_snapshot_hook_projection,
    ):
        import os
        from datetime import timedelta

        import archivebox.machine.models as machine_models
        from archivebox.core.models import ArchiveResult
        from archivebox.machine.models import Process

        # Cabbage showed captures interrupted by a restart as running for
        # "59h+": the timer counted from Snapshot.created_at because
        # downloaded_at is only set when a capture completes.
        process, _result = real_snapshot_hook_projection
        machine_models.Machine._current = process.machine
        now = timezone.now()
        type(snapshot).objects.filter(pk=snapshot.pk).update(created_at=now - timedelta(hours=59), retry_at=now - timedelta(hours=1))
        assert process.status == Process.StatusChoices.EXITED
        # A hook the interrupted attempt left mid-run; the restart reruns it.
        superseded = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="title",
            hook_name="on_Snapshot__54_title",
            status=ArchiveResult.StatusChoices.STARTED,
            start_ts=now - timedelta(hours=2),
        )

        def displayed_snapshot():
            response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            active_crawl = next(crawl for crawl in response.json()["active_crawls"] if crawl["id"] == str(snapshot.crawl_id))
            return next(item for item in active_crawl["active_snapshots"] if item["id"] == str(snapshot.id))

        client.force_login(admin_user)
        interrupted = displayed_snapshot()
        assert interrupted["status"] == "started"
        assert interrupted["worker_state"] == "interrupted"
        assert interrupted["started"] is None
        assert "worker_pid" not in interrupted

        # The runner starts it over: lease renewed and a hook running again.
        attempt_started_at = now - timedelta(minutes=5)
        type(snapshot).objects.filter(pk=snapshot.pk).update(retry_at=now + timedelta(seconds=60))
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.exit_code = None
        process.started_at = attempt_started_at
        process.ended_at = None
        process.save(update_fields=["status", "pid", "exit_code", "started_at", "ended_at", "modified_at"])

        resumed = displayed_snapshot()
        assert resumed["worker_state"] == "running"
        assert resumed["worker_pid"] == os.getpid()
        assert resumed["started"] == attempt_started_at.isoformat()
        assert str(superseded.id) not in {item["id"] for item in resumed["all_plugins"]}


def _progress_snapshot_id(item) -> str:
    # Queued rows are compact [id, url, title?] lists; detailed rows are dicts.
    return item[0] if isinstance(item, list) else item["id"]


class TestLiveProgressDisplayWindow:
    @pytest.mark.parametrize(
        ("urls", "expected_url"),
        [
            ('{"type":"Snapshot","url":"https://rerun.io/","title":"Rerun"}\nhttps://science.nasa.gov/', "https://rerun.io/"),
            ('  # Imported bookmarks\n\n{"type":"Snapshot","url":"https://rerun.io/"}', "https://rerun.io/"),
            ('{"type":"Crawl"}\nhttps://science.nasa.gov/', "https://science.nasa.gov/"),
            ("  # Empty crawl\n\n", None),
        ],
    )
    def test_live_progress_labels_crawls_with_parsed_seed_url(self, client, admin_user, urls, expected_url):
        from archivebox.crawls.models import Crawl

        crawl = Crawl.objects.create(urls=urls, created_by=admin_user)
        Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        displayed = next(item for item in response.json()["active_crawls"] if item["id"] == str(crawl.pk))
        assert displayed["label"] == (expected_url or str(crawl.pk))[:60]
        assert displayed["urls_preview"] == expected_url

    def test_collapsed_crawl_domains_and_submission_source(self, client, api_headers, admin_user):
        response = client.post(
            "/api/v1/cli/add",
            data={"urls": ["https://www.python.org/", "https://python.org/about/", "https://www.djangoproject.com/", "https://go.dev/"]},
            content_type="application/json",
            HTTP_ORIGIN="moz-extension://8b846704-22cb-4611-8076-c9dda416cf1f",
            **api_headers,
        )
        assert response.status_code == 200, response.content
        cid = response.json()["result"]["crawl_id"]
        client.force_login(admin_user)
        for expanded in ("", cid):
            progress = client.get(reverse("live_progress"), {"expanded_crawl": expanded}, HTTP_HOST=ADMIN_TEST_HOST)
            job = next(row for row in progress.json()["active_crawls"] if row["id"] == cid)
            assert job["domains"] == "python.org, djangoproject.com, …"
            assert job["source"] == "Browser Extension"

    def test_live_progress_previews_both_ends_of_the_queue(self, client, admin_user):
        from datetime import timedelta
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        jobs = [
            Crawl.objects.create(
                urls=f"https://docs.python.org/3/library/{module}.html",
                created_by=admin_user,
                created_at=now - timedelta(minutes=i),
            )
            for i, module in enumerate("os sys pathlib time re json asyncio ssl socket csv math uuid zipfile io abc types".split())
        ]
        # Editing an old crawl must not move it into the newest group.
        Crawl.objects.filter(pk=jobs[-1].pk).update(modified_at=now + timedelta(minutes=1))
        due = now + timedelta(days=12)
        Crawl.objects.filter(pk__in=[jobs[0].pk, jobs[4].pk]).update(retry_at=due)
        Snapshot.objects.create(crawl=jobs[3], url=jobs[3].urls)
        interrupted = Snapshot.objects.create(crawl=jobs[4], url=jobs[4].urls)
        ArchiveResult.objects.create(snapshot=interrupted, plugin="wget", status="started", start_ts=now)
        Snapshot.objects.create(crawl=jobs[-1], url=jobs[-1].urls, status="sealed", downloaded_at=now)
        client.force_login(admin_user)

        def tree(**params):
            response = client.get(reverse("live_progress"), {"expanded_crawl": "", **params}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200, response.content
            return response.json()

        payload = tree()
        assert [row["id"] for row in payload["active_crawls"]] == [str(job.pk) for job in jobs[:3]]
        preview = payload["queued_crawls"]
        assert [row["id"] for row in preview] == [str(job.pk) for job in jobs[3:5] + jobs[-5:]]
        assert [row["id"] for row in preview if row["has_started"]] == [str(jobs[4].pk), str(jobs[-1].pk)]
        assert all(row["domains"] == "docs.python.org" and "active_snapshots" not in row for row in preview)
        visible = payload["active_crawls"] + preview
        assert [row["id"] for row in visible] == [str(job.pk) for job in jobs[:5] + jobs[-5:]]
        assert payload["hidden_crawls"] == [{"status": "queued", "count": 6, "url": "/admin/crawls/crawl/?status__exact=queued"}]
        # Selecting a sparse row must load only that job's details and leave
        # the two ends of the queue in place.
        opened = tree(expanded_crawl=str(jobs[4].pk))
        assert [row["id"] for row in opened["active_crawls"] if not row.get("collapsed")] == [str(jobs[4].pk)]
        assert opened["queued_crawls"] == preview
        deadline = int(due.timestamp() * 1000)
        assert payload["active_crawls"][0]["retry_at"] == preview[1]["retry_at"] == deadline
        assert next(row for row in opened["active_crawls"] if not row.get("collapsed"))["retry_at"] == deadline
        assert not preview[0].get("retry_at")
        assert opened["hidden_crawls"] == payload["hidden_crawls"]
        assert not tree(crawl_id=str(jobs[0].pk)).get("queued_crawls")
        assert not tree(tree="0").get("queued_crawls")

        Crawl.objects.filter(pk__in=[job.pk for job in jobs[10:]]).update(status="sealed")
        payload = tree()
        assert [row["id"] for row in payload["queued_crawls"]] == [str(job.pk) for job in jobs[3:10]]
        assert payload["hidden_crawls"] == []

    @pytest.mark.parametrize(
        "error, label",
        [("net::ERR_CONNECTION_RESET", "Last error: connection reset"), ("HTTP 403: Forbidden", "Last error: 403")],
    )
    def test_scheduled_retry_badge(self, admin_user, live_server, browser_runtime, tmp_path, error, label):
        from urllib.parse import urlsplit
        from playwright.sync_api import expect, sync_playwright

        from archivebox.api.snapshot_rules import new_crawl
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl

        port = urlsplit(live_server.url).port
        set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
        source = Crawl.objects.create(urls="https://www.andreykurenkov.com/", created_by=admin_user, status="sealed")
        page = Snapshot.objects.create(crawl=source, url=source.urls, status="sealed", retry_at=None)
        ArchiveResult.objects.create(
            snapshot=page,
            plugin="chrome",
            hook_name="on_Snapshot__30_chrome_navigate",
            status="failed",
            output_str=f"{error} https://private.invalid/?token=hidden",
        )
        job = new_crawl(page, {"tags": "retry"}, {"event": "PERIODIC"})
        seed = Snapshot.objects.get(pk=job["snapshot_id"])
        page.save_tags([f"retried={timezone.localdate(seed.created_at)}"])
        seed.save_tags(["retry", "retries=1"])
        due = timezone.now() + timedelta(seconds=1021051)
        Crawl.objects.filter(pk=seed.crawl_id).update(retry_at=due)
        Snapshot.objects.filter(pk=seed.pk).update(retry_at=due)
        sibling = Snapshot.objects.create(crawl=seed.crawl, url="https://www.andreykurenkov.com/writing/", retry_at=due)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
            try:
                tab = browser.new_page(locale="en-US")
                tab.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
                tab.fill("#id_username", admin_user.username)
                tab.fill("#id_password", "testpassword")
                tab.locator('input[type="submit"]').click()
                toggle = tab.locator("#progress-collapse")
                if toggle.get_attribute("aria-expanded") == "false":
                    toggle.click()
                card = tab.locator(f'.crawl-item[data-crawl-id="{seed.crawl_id}"]')
                eta = card.locator(".crawl-header [data-retry-at]")
                expect(eta).to_have_text("Retry in 12 days")
                expect(eta).to_have_attribute(
                    "title",
                    tab.evaluate(
                        """ms => new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'medium'}).format(ms)""",
                        int(due.timestamp() * 1000),
                    ),
                )
                expect(card).not_to_contain_text("1021051s")
                expect(card).not_to_contain_text("Queued · New")
                row = card.locator(f'.snapshot-item[data-snapshot-id="{seed.pk}"]')
                other = card.locator(f'.snapshot-item[data-snapshot-id="{sibling.pk}"]')
                previous = row.locator(f'.snapshot-header a[href="/admin/core/snapshot/{page.pk}/change/"]')
                expect(previous).to_have_text(label)
                expect(previous).to_have_attribute("title", re.compile("ERR_CONNECTION_RESET|403 Forbidden"))
                expect(row.locator(".status-badge.queued")).to_have_text("queued")
                expect(other.locator(".snapshot-retry")).to_have_count(0)
                expect(other.locator(".status-badge")).to_have_text("queued")
                expect(card.locator(".crawl-queued")).to_have_count(0)
                expect(card).not_to_contain_text("token=hidden")
                for width in (1200, 320):
                    tab.set_viewport_size({"width": width, "height": 720})
                    expect(eta).to_be_visible()
                    expect(row.locator(".status-badge.queued")).to_be_visible()
                    assert previous.evaluate("el => el.scrollWidth <= el.clientWidth")
                    # The retry label can fit in its own box and still overlap
                    # the favicon when the URL runs out of space.
                    assert previous.evaluate(
                        """el => el.parentElement.querySelector('.snapshot-favicon').getBoundingClientRect().right
                            <= el.getBoundingClientRect().left""",
                    )
                    assert require(row.bounding_box())["height"] <= require(other.bounding_box())["height"]
                    if width == 320:
                        expect(card.locator(".crawl-stats time")).to_be_hidden()
                    assert card.evaluate("el => el.scrollWidth <= el.clientWidth")
                    card.screenshot(path=tmp_path / f"retry-{width}.png")
                card.locator(".crawl-toggle").click()
                expect(eta).to_have_text("Retry in 12 days")
                expect(previous).to_have_count(0)
            finally:
                browser.close()

    def test_live_progress_shows_three_crawls_started_then_paused_then_queued(self, client, admin_user):
        from datetime import timedelta
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        other_user = user_manager().create_user(username="other-window-owner")

        def make_crawl(name, status, age_minutes, owner=admin_user, created_at=None):
            crawl = Crawl.objects.create(urls=f"https://example.com/{name}", created_by=owner)
            Crawl.objects.filter(pk=crawl.pk).update(
                status=status,
                modified_at=now - timedelta(minutes=age_minutes),
                created_at=created_at or now - timedelta(minutes=age_minutes),
                retry_at=None,
            )
            return str(crawl.pk)

        started = [make_crawl(f"started-{i}", Crawl.StatusChoices.STARTED, i + 1) for i in range(2)]
        paused = [make_crawl(f"paused-{i}", Crawl.StatusChoices.PAUSED, 10 + i) for i in range(3)]
        # Paused more than 12h ago with no runnable work: not part of the window.
        stale_paused = make_crawl("paused-stale", Crawl.StatusChoices.PAUSED, 3 * 24 * 60)
        queued = [make_crawl(f"queued-{i}", Crawl.StatusChoices.QUEUED, 20 + i) for i in range(4)]
        other_started = make_crawl("other-started", Crawl.StatusChoices.STARTED, 0, owner=other_user)

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        payload = response.json()
        # Superuser: newest started crawl overall is the other user's crawl.
        assert [crawl["id"] for crawl in payload["active_crawls"]] == [other_started, *started]
        assert [crawl["status"] for crawl in payload["active_crawls"]] == [Crawl.StatusChoices.STARTED] * 3
        assert payload["crawls_active"] == 3
        assert payload["crawls_queued"] == 4
        assert payload["hidden_crawls"] == [
            {"status": "paused", "count": 3, "url": "/admin/crawls/crawl/?status__exact=paused"},
            {"status": "queued", "count": 4, "url": "/admin/crawls/crawl/?status__exact=queued"},
        ]
        # The "more" links are real admin filters returning the same status rows.
        expected_admin_rows = {
            "paused": {*paused, stale_paused},
            "queued": set(queued),
        }
        for hidden in payload["hidden_crawls"]:
            admin_response = client.get(hidden["url"], HTTP_HOST=ADMIN_TEST_HOST)
            assert admin_response.status_code == 200
            changelist = admin_response.context["cl"]
            assert {str(row.pk) for row in changelist.result_list} == expected_admin_rows[hidden["status"]]
            assert changelist.result_count == len(expected_admin_rows[hidden["status"]])

        # Free two started slots: paused (newest first) fill before queued.
        Crawl.objects.filter(pk__in=[other_started, started[1]]).update(status=Crawl.StatusChoices.SEALED)
        payload = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        assert [crawl["id"] for crawl in payload["active_crawls"]] == [started[0], paused[0], paused[1]]
        assert [crawl["status"] for crawl in payload["active_crawls"]] == ["started", "paused", "paused"]
        assert payload["hidden_crawls"] == [
            {"status": "paused", "count": 1, "url": "/admin/crawls/crawl/?status__exact=paused"},
            {"status": "queued", "count": 4, "url": "/admin/crawls/crawl/?status__exact=queued"},
        ]

        # No started/paused work: queued crawls fill the window, oldest-modified hidden.
        Crawl.objects.filter(pk__in=[started[0], *paused, stale_paused]).update(status=Crawl.StatusChoices.SEALED)
        payload = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        assert [crawl["id"] for crawl in payload["active_crawls"]] == queued[:3]
        assert payload["hidden_crawls"] == [
            {"status": "queued", "count": 1, "url": "/admin/crawls/crawl/?status__exact=queued"},
        ]

        # Nothing truncated: no "more" links at all.
        Crawl.objects.filter(pk=queued[3]).update(status=Crawl.StatusChoices.SEALED)
        payload = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        assert [crawl["id"] for crawl in payload["active_crawls"]] == queued[:3]
        assert payload["hidden_crawls"] == []

    def test_library_progress_uses_the_viewers_queue_before_the_first_poll(self, client, admin_user, crawl, django_assert_num_queries):
        from django.core.cache import cache
        from lxml.html import fromstring

        from archivebox.progressmonitor.views import has_live_progress

        cache.clear()
        # A queued crawl has no snapshots during setup. The first response
        # needs only its existence, and subsequent pages can share the poll.
        with django_assert_num_queries(1):
            assert has_live_progress(admin_user)
        client.force_login(admin_user)
        library = client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
        assert library.status_code == 200
        monitor = fromstring(library.content).get_element_by_id("progress-monitor")
        assert "empty" not in monitor.classes
        assert "data-hide-when-idle" in monitor.attrib
        payload = client.get(reverse("live_progress"), {"poll": 1, "tree": 0}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert payload["crawls_queued"] == 1
        with django_assert_num_queries(0):
            assert has_live_progress(admin_user)

        # Both staff members can view the Library, but the other one has no
        # permission to see this private crawl, even with a warm admin sample.
        other = user_manager().create_user(username="staff", is_staff=True)
        grant(other, "core.view_snapshot", "crawls.view_crawl")
        assert other.has_perm("crawls.view_crawl")
        with django_assert_num_queries(1):
            assert not has_live_progress(other)
        client.force_login(other)
        library = client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
        assert library.status_code == 200
        monitor = fromstring(library.content).get_element_by_id("progress-monitor")
        assert "empty" in monitor.classes
        assert "data-hide-when-idle" in monitor.attrib
        payload = client.get(reverse("live_progress"), {"poll": 1, "tree": 0}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert payload["crawls_queued"] == 0
        with django_assert_num_queries(0):
            assert not has_live_progress(other)
            assert has_live_progress(admin_user)
        cache.clear()

    def test_library_hides_progress_for_a_started_snapshot_after_its_hook_exits(
        self,
        client,
        admin_user,
        snapshot,
        real_snapshot_hook_projection,
    ):
        from django.core.cache import cache
        from lxml.html import fromstring

        from archivebox.machine.models import Process

        # The snapshot remains started until finalization. This viewer can see
        # the snapshot, but its parent crawl must not keep the strip open.
        process, _ = real_snapshot_hook_projection
        assert process.status == Process.StatusChoices.EXITED
        assert process.exit_code == 0
        snapshot.refresh_from_db()
        assert snapshot.status == snapshot.StatusChoices.STARTED
        admin_user.is_superuser = False
        admin_user.save(update_fields=["is_superuser"])
        grant(admin_user, "core.view_snapshot")
        client.force_login(admin_user)
        cache.clear()
        library = client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
        assert library.status_code == 200
        document = fromstring(library.content)
        assert document.xpath("//tr[@data-snapshot-id=$id]", id=str(snapshot.pk))
        monitor = document.get_element_by_id("progress-monitor")
        assert "empty" in monitor.classes
        assert "data-hide-when-idle" in monitor.attrib
        payload = client.get(reverse("live_progress"), {"poll": 1, "tree": 0}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert payload["snapshots_active"] == payload["snapshots_queued"] == 0
        assert "crawls_queued" not in payload
        cache.clear()

    def test_live_progress_hidden_crawl_links_are_scoped_to_staff_owner(self, client, admin_user):
        from archivebox.crawls.models import Crawl

        admin_user.is_superuser = False
        admin_user.save(update_fields=["is_superuser"])
        grant(admin_user, "core.view_snapshot", "crawls.view_crawl")
        other_user = user_manager().create_user(username="other-hidden-owner")
        own = []
        for i in range(5):
            crawl = Crawl.objects.create(urls=f"https://example.com/own-{i}", created_by=admin_user)
            own.append(str(crawl.pk))
        Crawl.objects.filter(pk__in=own).update(status=Crawl.StatusChoices.STARTED)
        for i in range(4):
            crawl = Crawl.objects.create(urls=f"https://example.com/other-{i}", created_by=other_user)
            Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["crawls_active"] == 5
        assert len(payload["active_crawls"]) == 3
        assert {crawl["id"] for crawl in payload["active_crawls"]} <= set(own)
        assert payload["hidden_crawls"] == [
            {
                "status": "started",
                "count": 2,
                "url": "/admin/crawls/crawl/?status__exact=started",
            },
        ]

        # The changelist also includes delegated crawls. Check the actual
        # rows reached through the link, including exclusion of other owners.
        listing = client.get(payload["hidden_crawls"][0]["url"], HTTP_HOST=ADMIN_TEST_HOST)
        assert listing.status_code == 200
        assert {str(row.pk) for row in listing.context["cl"].result_list} == set(own)

    def test_live_progress_shares_twenty_snapshot_budget_started_first(self, client, admin_user):
        from datetime import timedelta
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        newer = Crawl.objects.create(urls="https://example.com/newer", created_by=admin_user)
        older = Crawl.objects.create(urls="https://example.com/older", created_by=admin_user)
        Crawl.objects.filter(pk=newer.pk).update(status=Crawl.StatusChoices.STARTED, modified_at=now)
        Crawl.objects.filter(pk=older.pk).update(status=Crawl.StatusChoices.STARTED, modified_at=now - timedelta(minutes=5))

        layout = {
            newer: {Snapshot.StatusChoices.STARTED: 15, Snapshot.StatusChoices.QUEUED: 5, Snapshot.StatusChoices.SEALED: 2},
            older: {Snapshot.StatusChoices.STARTED: 8, Snapshot.StatusChoices.QUEUED: 4},
        }
        index = 0
        for crawl, counts in layout.items():
            rows = []
            for status, count in counts.items():
                for _ in range(count):
                    index += 1
                    rows.append(
                        Snapshot(
                            crawl=crawl,
                            url=f"https://example.com/{crawl.pk}/{status}/{index}",
                            timestamp=str(now.timestamp() + index),
                            status=status,
                        ),
                    )
            Snapshot.objects.bulk_create(rows)
            # Distinct modified_at per row so the started/queued orders are stable.
            for offset, snapshot_id in enumerate(Snapshot.objects.filter(crawl=crawl).order_by("timestamp").values_list("id", flat=True)):
                Snapshot.objects.filter(pk=snapshot_id).update(modified_at=now - timedelta(seconds=offset))

        client.force_login(admin_user)
        response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        payload = response.json()
        crawls = {crawl["id"]: crawl for crawl in payload["active_crawls"]}
        assert list(crawls) == [str(newer.pk), str(older.pk)]

        def displayed(crawl, status):
            return [
                _progress_snapshot_id(item)
                for item in crawls[str(crawl.pk)]["active_snapshots"]
                if _progress_snapshot_id(item)
                in {str(pk).replace("-", "") for pk in Snapshot.objects.filter(crawl=crawl, status=status).values_list("id", flat=True)}
            ]

        total_displayed = sum(len(crawl["active_snapshots"]) for crawl in crawls.values())
        assert total_displayed == 20
        # Started rows from both crawls are allocated before any queued row.
        assert len(displayed(newer, Snapshot.StatusChoices.STARTED)) == 15
        assert len(displayed(older, Snapshot.StatusChoices.STARTED)) == 5
        assert displayed(newer, Snapshot.StatusChoices.QUEUED) == []
        assert displayed(older, Snapshot.StatusChoices.QUEUED) == []
        newest_older_started = [
            str(pk).replace("-", "")
            for pk in Snapshot.objects.filter(crawl=older, status=Snapshot.StatusChoices.STARTED)
            .order_by("-modified_at")
            .values_list("id", flat=True)[:5]
        ]
        assert sorted(displayed(older, Snapshot.StatusChoices.STARTED)) == sorted(newest_older_started)

        def hidden_url(crawl, status):
            return f"/admin/core/snapshot/?crawl_id__exact={str(crawl.pk).replace('-', '')}&snapshot_status={status}"

        assert crawls[str(newer.pk)]["hidden_snapshots"] == [
            {"status": "queued", "count": 5, "url": hidden_url(newer, "queued")},
        ]
        assert crawls[str(older.pk)]["hidden_snapshots"] == [
            {"status": "started", "count": 3, "url": hidden_url(older, "started")},
            {"status": "queued", "count": 4, "url": hidden_url(older, "queued")},
        ]
        for crawl, counts in layout.items():
            for hidden in crawls[str(crawl.pk)]["hidden_snapshots"]:
                shown = len(displayed(crawl, hidden["status"]))
                assert shown + hidden["count"] == counts[hidden["status"]]
                admin_response = client.get(hidden["url"], HTTP_HOST=ADMIN_TEST_HOST)
                assert admin_response.status_code == 200
                changelist = admin_response.context["cl"]
                assert changelist.result_count == counts[hidden["status"]]
                assert {row.pk for row in changelist.result_list} == set(
                    Snapshot.objects.filter(crawl=crawl, status=hidden["status"]).values_list("id", flat=True),
                )

        # Expand one visible crawl/status without stealing the default window.
        bucket = f"{str(older.pk).replace('-', '')}:queued"
        response = client.get(reverse("live_progress"), {"more_snapshots": bucket}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        crawls = {crawl["id"]: crawl for crawl in response.json()["active_crawls"]}
        assert len(displayed(older, Snapshot.StatusChoices.QUEUED)) == 4
        assert displayed(newer, Snapshot.StatusChoices.QUEUED) == []
        assert len(displayed(newer, Snapshot.StatusChoices.STARTED)) == 15
        assert sorted(displayed(older, Snapshot.StatusChoices.STARTED)) == sorted(newest_older_started)
        assert [item["status"] for item in crawls[str(older.pk)]["hidden_snapshots"]] == ["started"]

        # Once started rows fit, the remaining budget flows to queued rows.
        Snapshot.objects.filter(crawl=newer, status=Snapshot.StatusChoices.STARTED).update(status=Snapshot.StatusChoices.SEALED)
        payload = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()
        crawls = {crawl["id"]: crawl for crawl in payload["active_crawls"]}
        assert len(displayed(older, Snapshot.StatusChoices.STARTED)) == 8
        assert len(displayed(newer, Snapshot.StatusChoices.QUEUED)) == 5
        assert len(displayed(older, Snapshot.StatusChoices.QUEUED)) == 4
        assert sum(len(crawl["active_snapshots"]) for crawl in crawls.values()) == 17
        assert crawls[str(newer.pk)]["hidden_snapshots"] == []
        assert crawls[str(older.pk)]["hidden_snapshots"] == []

    def test_live_progress_header_only_poll_counts_workers_outside_window(
        self,
        client,
        admin_user,
        snapshot,
        snapshot_hook_without_result,
    ):
        from datetime import timedelta

        from django.core.cache import cache

        import archivebox.machine.models as machine_models
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Process
        from archivebox.tests.test_ui_admin_links import _create_machine

        process = snapshot_hook_without_result
        machine_models.Machine._current = process.machine
        process.status = Process.StatusChoices.RUNNING
        process.pid = os.getpid()
        process.ended_at = None
        process.save(update_fields=["status", "pid", "ended_at", "modified_at"])

        now = timezone.now()
        Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.STARTED, modified_at=now - timedelta(hours=1))
        newer_crawls = []
        for i in range(3):
            crawl = Crawl.objects.create(urls=f"https://example.com/newer-{i}", created_by=admin_user)
            Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED, modified_at=now - timedelta(minutes=i))
            newer_crawls.append(str(crawl.pk))
        Crawl.objects.create(urls="https://example.com/queued", created_by=admin_user)

        client.force_login(admin_user)
        cache.clear()
        collapsed = client.get(reverse("live_progress"), {"poll": 1, "tree": 0}, HTTP_HOST=ADMIN_TEST_HOST).json()
        assert collapsed["snapshots_active"] == 1
        assert collapsed["crawls_active"] == 4
        assert collapsed["crawls_queued"] == 1
        assert "active_crawls" not in collapsed
        full_response = client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST)
        assert full_response.status_code == 200, full_response.content
        full = full_response.json()
        assert [crawl["id"] for crawl in full["active_crawls"]] == newer_crawls
        assert str(snapshot.crawl_id) not in {crawl["id"] for crawl in full["active_crawls"]}
        assert full["hidden_crawls"] == [
            {"status": "started", "count": 1, "url": "/admin/crawls/crawl/?status__exact=started"},
            {"status": "queued", "count": 1, "url": "/admin/crawls/crawl/?status__exact=queued"},
        ]
        assert full["crawls_active"] == 4
        assert full["crawls_queued"] == 1
        assert full["snapshots_active"] == 1
        # The running hook belongs to a started snapshot outside the window.
        assert full["total_workers"] == 1

        header_response = client.get(reverse("live_progress"), {"tree": "0"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert header_response.status_code == 200, header_response.content
        header = header_response.json()
        assert "active_crawls" not in header
        assert "hidden_crawls" not in header
        assert header["total_workers"] == 1
        tree_keys = {"active_crawls", "hidden_crawls", "server_time"}
        assert {key: value for key, value in header.items() if key != "server_time"} == {
            key: value for key, value in full.items() if key not in tree_keys
        }

        # Both paths must also work when a different node serves the UI.
        Process.objects.filter(pk=process.pk).update(machine=_create_machine())
        cache.clear()
        for tree in (0, 1):
            payload = client.get(reverse("live_progress"), {"poll": 1, "tree": tree}, HTTP_HOST=ADMIN_TEST_HOST).json()
            assert payload["snapshots_active"] == 1

        # Once the hook exits, both poll shapes drop the worker.
        Process.objects.filter(pk=process.pk).update(status=Process.StatusChoices.EXITED, ended_at=timezone.now())
        cache.clear()
        assert client.get(reverse("live_progress"), {"poll": 1, "tree": 0}, HTTP_HOST=ADMIN_TEST_HOST).json()["snapshots_active"] == 0
        assert client.get(reverse("live_progress"), {"tree": "0"}, HTTP_HOST=ADMIN_TEST_HOST).json()["total_workers"] == 0
        assert client.get(reverse("live_progress"), HTTP_HOST=ADMIN_TEST_HOST).json()["total_workers"] == 0
