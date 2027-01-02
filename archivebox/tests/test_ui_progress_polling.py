# ci-runner: hosted
# ci-workers: 1
# save_output starts an all-plugin capture once per pytest process.
"""Real browser polling against Django under slow and disconnected transport."""

from archivebox.tests.conftest import set_machine_config
from archivebox.tests import require
import re
import time
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.fixture(autouse=True)
def isolate_progress_samples():
    from django.core.cache import cache

    # Transactional tests replace the collection's rows, but Django's process
    # cache otherwise retains header samples from the previous collection.
    cache.clear()
    yield
    cache.clear()


@pytest.mark.django_db(transaction=True)
def test_offscreen_progress_backs_off_and_resumes(admin_user, snapshot, live_server, browser_runtime):
    snapshot.status = "queued"
    snapshot.save(update_fields=["status"])
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1200, "height": 600})
        page.clock.install()
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url("**/admin/")
        # The native clients reparent this same monitor. Give the live admin
        # panel a scroll container so this test works with a sticky header too.
        page.locator("#progress-monitor").evaluate("""monitor => {
            const viewport = document.createElement('div');
            viewport.id = 'progress-test-viewport';
            viewport.style.cssText = 'position:fixed;inset:10vh 0 auto;z-index:10000;height:40vh;overflow-y:auto';
            const spacer = document.createElement('div');
            spacer.style.height = '100vh';
            document.body.append(viewport);
            viewport.append(monitor, spacer);
        }""")
        viewport = page.locator("#progress-test-viewport")
        toggle = page.locator("#progress-collapse")
        polls = []
        page.on("request", lambda r: polls.append(r.url) if urlsplit(r.url).path == "/progress.json" else None)
        if toggle.get_attribute("aria-expanded") == "false":
            toggle.click()
        with page.expect_response(lambda r: urlsplit(r.url).path == "/progress.json" and "tree=0" not in r.url) as full:
            pass
        assert "active_crawls" in full.value.json()
        polls.clear()
        with page.expect_response(lambda r: "background=1" in r.url, timeout=9000) as passive:
            viewport.evaluate("el => el.scrollTop = el.scrollHeight")
        assert "active_crawls" not in passive.value.json()
        page.wait_for_timeout(5200)
        assert polls == [passive.value.url]
        with page.expect_response(lambda r: urlsplit(r.url).path == "/progress.json" and "tree=0" not in r.url) as resumed:
            viewport.evaluate("el => el.scrollTop = 0")
        assert "active_crawls" in resumed.value.json()
        with page.expect_response(lambda r: "tree=0" in r.url) as collapsed:
            toggle.click()
        assert "active_crawls" not in collapsed.value.json()
        page.clock.pause_at(page.evaluate("Date.now() / 1000 + 1"))
        page.evaluate("""() => {
            window.progressRequests = 0;
            const fetchProgress = window.fetch;
            window.fetch = function(input, ...args) {
                if (new URL(input.url || input, location.href).pathname === '/progress.json') window.progressRequests++;
                return fetchProgress.call(this, input, ...args);
            };
        }""")

        def show_header(visible):
            viewport.evaluate(
                """async (el, visible) => {
                    await new Promise(resolve => {
                        const observer = new IntersectionObserver(([entry]) => {
                            if ((entry.isIntersecting && entry.intersectionRect.height > 0) !== visible) return;
                            observer.disconnect();
                            resolve();
                        });
                        observer.observe(el.querySelector('#progress-monitor'));
                        el.scrollTop = visible ? 0 : el.scrollHeight;
                    });
                }""",
                visible,
            )

        # Anchor a new ordinary compact interval after a sustained absence.
        show_header(False)
        with page.expect_response(lambda r: "background=1" in r.url):
            page.clock.run_for(5000)
        with page.expect_response(lambda r: "tree=0" in r.url and "background=1" not in r.url):
            show_header(True)
        count = page.evaluate("progressRequests")
        page.clock.run_for(1250)
        show_header(False)
        # Even if the ordinary timer fires during the viewport exit, there is
        # no request until its next scheduled visible poll.
        page.clock.run_for(3900)
        assert page.evaluate("progressRequests") == count
        show_header(True)
        assert page.evaluate("progressRequests") == count
        with page.expect_response(lambda r: "tree=0" in r.url and "background=1" not in r.url) as next_summary:
            page.clock.run_for(5000)
        assert next_summary.value.status == 200

        # Changing to details while out of view must not reuse a summary timer.
        show_header(False)
        toggle.evaluate("el => el.click()")
        with page.expect_response(lambda r: "/progress.json" in r.url and "tree=0" not in r.url) as expanded:
            show_header(True)
        assert "active_crawls" in expanded.value.json()
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_compact_progress_header_reveals_overflow_on_expand(admin_user, snapshot, live_server, browser_runtime, tmp_path):
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_ui_admin_links import _create_machine

    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**(machine.config or {}), "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    # Throughput is visible only during a live capture with recent output.
    now = timezone.now()
    Process.objects.create(machine=machine, process_type="binary", pwd=str(snapshot.output_dir), status="running", started_at=now)
    Snapshot.objects.create(crawl=snapshot.crawl, url="https://news.ycombinator.com/", status="queued")
    saved = Snapshot.objects.create(crawl=snapshot.crawl, url="https://archivebox.io/", status="sealed", downloaded_at=now)
    ArchiveResult.objects.create(
        snapshot=saved,
        plugin="dom",
        hook_name="on_Snapshot__51_dom",
        status="succeeded",
        output_size=500,
        start_ts=now,
        end_ts=now,
    )
    for node in (machine, _create_machine(), _create_machine()):
        Machine.objects.filter(pk=node.pk).update(
            stats={"sampled_at": time.time(), "cpu_count": 4, "cpu_load": [1, 2, 3], "mem_virt_used_pct": 50, "disk_data_free_gb": 25},
        )
        Process.objects.create(machine=node, process_type="hook")
    Snapshot.objects.filter(pk=snapshot.pk).update(output_size=9 * 1024**4 // 2)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 320, "height": 700}, is_mobile=True, has_touch=True)
        page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        header = page.locator("#progress-monitor .header-bar")
        toggle = header.locator("#progress-collapse")
        badges = header.locator(".metric-badge:visible")
        expect(header.locator("#metric-status")).to_contain_text("queued")
        # The first poll starts the sampler. Compare the same badges before
        # and after expansion once the next poll inserts throughput.
        header.locator("#metric-throughput:not([hidden])").wait_for(state="attached")
        storage = header.locator("#metric-storage")
        expect(storage.locator("#metric-nodes")).to_have_text("3")
        expect(storage.locator("#metric-size")).to_have_text("4.5 TB")
        expect(storage.locator("svg:visible")).to_have_count(2)
        if toggle.get_attribute("aria-expanded") == "true":
            toggle.click()

        for width in (320, 390, 768, 1280, 320):
            page.set_viewport_size({"width": width, "height": 700})
            header.screenshot(path=str(tmp_path / f"progress-header-{width}.png"))
            compact = badges.evaluate_all("els => els.map(el => el.id)")
            boxes = badges.evaluate_all("els => els.map(el => el.getBoundingClientRect().toJSON())")
            assert compact[:2] == ["metric-status", "metric-storage"]
            # Real host pressure can introduce an alert during the test. Only
            # that case may wrap, and every alert must remain fully visible.
            alerts = header.locator(":is(.warning, .error):not([hidden])")
            has_alerts = alerts.count() > 0
            if has_alerts:
                for alert in alerts.all():
                    expect(alert).to_be_visible()
                    expect(alert).to_be_in_viewport(ratio=1)
            else:
                assert max(b["top"] for b in boxes) - min(b["top"] for b in boxes) <= 1
            assert max(b["right"] for b in boxes) <= require(toggle.bounding_box())["x"]

            header.tap(position={"x": 2, "y": 2})
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expanded = badges.evaluate_all("els => els.map(el => el.id)")
            assert compact == expanded[: len(compact)]
            if width == 320:
                if has_alerts:
                    assert compact == expanded
                else:
                    assert len(compact) < len(expanded)
                nodes = header.locator("#metric-nodes")
                expect(nodes).to_be_visible()
                expect(nodes).to_have_text("3")
                assert nodes.evaluate("el => getComputedStyle(el).color") == "rgb(41, 59, 78)"
                assert storage.locator("#metric-size").evaluate("el => getComputedStyle(el).borderLeftWidth") == "1px"
                expect(header.locator(".metric-hostname")).to_be_hidden()
                expect(header.locator("#metric-throughput")).to_be_visible()
                expect(header.locator("#metric-web")).to_be_hidden()
                header.screenshot(path=str(tmp_path / "progress-header-expanded.png"))
            if width == 1280:
                assert compact == expanded
            header.locator("#metric-status").tap()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            tooltip = page.get_by_role("tooltip")
            expect(tooltip).to_contain_text("Snapshots:")
            storage.locator("#metric-nodes").tap()
            expect(tooltip.locator("table")).to_be_visible()
            storage.locator("#metric-size").tap()
            expect(tooltip).to_contain_text("Estimated collection size")
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expect(tooltip).to_be_in_viewport(ratio=1)
            header.tap(position={"x": 2, "y": 2})
            expect(tooltip).to_be_hidden()
            expect(toggle).to_have_attribute("aria-expanded", "false")
            # Mouse and touch can alternate without changing viewport size.
            header.locator("#metric-status svg").click()
            expect(toggle).to_have_attribute("aria-expanded", "true")
            storage.locator("#metric-size").click()
            expect(toggle).to_have_attribute("aria-expanded", "false")

        toggle.focus()
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        page.locator("#progress-monitor .progress-content").tap(position={"x": 2, "y": 2})
        expect(toggle).to_have_attribute("aria-expanded", "false")
        page.reload()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_empty_snapshot_preserves_progress_details_preference(snapshot, live_server, browser_runtime, tmp_path):

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.status = "queued"
    snapshot.permissions = "public"
    snapshot.save(update_fields=["status", "permissions"])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}")
        monitor = page.locator("#progress-monitor")
        toggle = page.locator("#progress-collapse")
        expect(page.get_by_role("heading", name="Queued for archiving")).to_be_visible()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(monitor).not_to_have_class(re.compile(r"\bcollapsed\b"))
        expect(page.locator("#idle-message")).not_to_be_visible()
        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        page.reload()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        assert "collapsed" in (monitor.get_attribute("class") or "").split()
        with page.expect_response(
            lambda response: urlsplit(response.url).path == "/progress.json" and "tree=0" in response.url,
        ) as summary_info:
            pass
        assert summary_info.value.status == 200
        assert "active_crawls" not in summary_info.value.json()
        page.screenshot(path=str(tmp_path / "queued-collapsed.png"))
        with page.expect_response(
            lambda response: urlsplit(response.url).path == "/progress.json" and "tree=0" not in response.url,
        ) as details_info:
            toggle.click()
        assert details_info.value.status == 200
        assert "active_crawls" in details_info.value.json()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        assert "collapsed" not in (monitor.get_attribute("class") or "").split()
        expect(page.locator("#idle-message")).not_to_be_visible()
        expect(monitor.locator(f'.snapshot-item[data-snapshot-id="{snapshot.pk}"]')).to_be_visible()
        page.screenshot(path=str(tmp_path / "queued-expanded.png"))
        browser.close()


@pytest.mark.django_db(transaction=True)
def test_progress_poll_serializes_slow_requests_and_recovers_after_disconnect(admin_user, snapshot, live_server, browser_runtime, tmp_path):

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.status = "queued"
    snapshot.save(update_fields=["status"])
    origin = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{origin}/admin/login/")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.locator('input[type="submit"]').click()
        page.wait_for_url(f"{origin}/admin/")
        # Leave the first monitor before measuring the new document's requests.
        page.goto("about:blank")
        pending = set()
        overlaps = []
        started = {}
        durations = []

        def requested(request):
            if urlsplit(request.url).path == "/progress.json":
                if pending:
                    overlaps.append(len(pending))
                pending.add(request)
                started[request] = time.monotonic()

        def finished(request):
            if request in pending:
                durations.append(time.monotonic() - started.pop(request))
                pending.remove(request)

        page.on("request", requested)
        page.on("requestfinished", finished)
        page.on("requestfailed", finished)
        cdp = context.new_cdp_session(page)
        # Delay actual HTTP transport beyond the one-second poll interval;
        # Django still handles every request and supplies unmodified responses.
        cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 2200, "downloadThroughput": -1, "uploadThroughput": -1})
        page.goto(f"{origin}/admin/core/snapshot/", wait_until="domcontentloaded")
        response = None
        for _ in range(2):
            with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json") as response_info:
                pass
            response = response_info.value
            assert response.status == 200
            assert response.json()["snapshots_queued"] >= 1
            # Live progress must bypass Chromium's shared HTTP-cache entry lock,
            # even before the server's private/no-store response arrives.
            assert response.request.header_value("cache-control") == "no-cache"
            response.finished()
        web = page.locator("#metric-web")
        expect(web).to_be_hidden()
        expect(web).to_be_visible(timeout=15000)
        assert response is not None
        hostname = response.json()["server_hostname"]
        expect(web).to_have_text(re.compile(rf"^\d+ms - {re.escape(hostname)}$"))
        assert hostname in require(web.get_attribute("title"))
        assert web.locator(".metric-hostname").evaluate("el => getComputedStyle(el).textOverflow") == "ellipsis"
        page.locator("#progress-monitor .header-bar").screenshot(path=str(tmp_path / "latency.png"))
        assert "warning" in require(web.get_attribute("class")).split()
        # A warning can be wider than the space left beside the queue.
        # Collapsing the tree must still leave the whole warning readable.
        page.set_viewport_size({"width": 320, "height": 700})
        toggle = page.locator("#progress-collapse")
        for expanded in ("true", "false"):
            if toggle.get_attribute("aria-expanded") != expanded:
                toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", expanded)
            expect(web).to_be_visible()
            expect(web).to_be_in_viewport(ratio=1)
        assert durations and min(durations) > 1, durations
        assert not overlaps, f"Started new progress requests while {overlaps} requests were pending"

        # The collapsed poll interval is five seconds. Wait for the browser to
        # report the failed poll before checking how the UI handled it.
        with page.expect_event("requestfailed", predicate=lambda request: urlsplit(request.url).path == "/progress.json"):
            cdp.send("Network.emulateNetworkConditions", {"offline": True, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})
        expect(web).to_have_text("Web unavailable")
        expect(web).to_be_visible()
        expect(web).to_be_in_viewport(ratio=1)
        assert "error" in require(web.get_attribute("class")).split()
        cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})
        with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json") as recovered_info:
            pass
        recovered = recovered_info.value
        assert recovered.status == 200
        assert recovered.json()["snapshots_queued"] >= 1
        expect(web).to_be_hidden()
        assert "HTTP 200" in (page.locator("#metric-web").get_attribute("title") or "")
        assert not overlaps
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "collapsed,with_output,details_offscreen",
    [(False, False, False), (False, True, False), (True, False, False), (True, True, False), (False, False, True)],
)
def test_empty_snapshot_loads_finished_results_from_scoped_poll(
    snapshot,
    live_server,
    browser_runtime,
    tmp_path,
    collapsed,
    with_output,
    details_offscreen,
):
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import parse_qs
    from django.db import connections
    from archivebox.core.models import Snapshot
    from archivebox.tests.test_snapshot_output_stacks import save_output

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.status = "queued"
    snapshot.permissions = "public"
    snapshot.save(update_fields=["status", "permissions"])

    def finish_capture(other=False):
        try:
            if other:
                Snapshot.objects.create(url="https://example.org/other", crawl=snapshot.crawl, status="sealed", permissions="public")
            else:
                if with_output:
                    save_output(snapshot, "singlefile", "singlefile.html")
                snapshot.status = "sealed"
                snapshot.title = "Finished capture from live poll"
                snapshot.save(update_fields=["status", "title"])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        navigations = []
        page.on(
            "request",
            lambda request: (
                navigations.append(request.url) if request.is_navigation_request() and request.frame == page.main_frame else None
            ),
        )
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}")
        expect(page.get_by_role("heading", name="Queued for archiving")).to_be_visible()
        if collapsed:
            page.locator("#progress-collapse").click()
        if details_offscreen:
            with page.expect_response(
                lambda response: (
                    (query := parse_qs(urlsplit(response.url).query)).get("tree") == ["0"]
                    and "background" not in query
                    and urlsplit(response.url).path == "/progress.json"
                ),
            ):
                page.add_style_tag(content="#progress-monitor .progress-content { margin-top: 150vh; }")
                expect(page.locator("#progress-monitor .header-bar")).to_be_in_viewport()
                expect(page.locator("#progress-monitor .progress-content")).not_to_be_in_viewport()
        initial_navigations = len(navigations)
        # A different completed snapshot must not refresh this still-queued page.
        writer.submit(finish_capture, True).result()
        with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json"):
            pass
        expect(page.get_by_role("heading", name="Queued for archiving")).to_be_visible()
        assert len(navigations) == initial_navigations

        writer.submit(finish_capture).result()
        expect(page).to_have_title("Finished capture from live poll")
        if with_output:
            expect(page.locator("#snapshot-empty-state")).to_have_count(0)
            page.get_by_role("button", name=re.compile(r"^Web, (?:[0-9.]+ [KMGT]?B, )?1 output$")).click()
            expect(page.locator('.stack-tray .thumb-card[data-plugin-name="singlefile"]')).to_be_visible()
            expect(
                page.frame_locator("#main-frame").frame_locator("#document").get_by_role("heading", name="Reading a tide table"),
            ).to_be_visible()
        else:
            expect(page.get_by_role("heading", name="No archive outputs", exact=True)).to_be_visible()
            expect(page.locator("#main-frame")).to_have_count(0)
        expect(page.locator("#progress-monitor")).to_have_count(0)
        # A terminal empty capture must not reload repeatedly.
        page.wait_for_timeout(2200)
        assert len(navigations) == initial_navigations + 1
        page.screenshot(path=str(tmp_path / f"finished-{with_output}-{collapsed}-{details_offscreen}.png"))
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("open_files", [False, True])
def test_sealing_snapshot_preserves_open_output_or_files(snapshot, live_server, browser_runtime, open_files):
    from concurrent.futures import ThreadPoolExecutor
    from django.db import connections
    from archivebox.tests.test_snapshot_output_stacks import save_output

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    snapshot.status = "started"
    snapshot.permissions = "public"
    snapshot.save(update_fields=["status", "permissions"])
    if not open_files:
        save_output(snapshot, "singlefile", "singlefile.html")

    def seal():
        try:
            snapshot.status = "sealed"
            snapshot.save(update_fields=["status"])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as writer, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        navigations = []
        page.on(
            "request",
            lambda request: (
                navigations.append(request.url) if request.is_navigation_request() and request.frame == page.main_frame else None
            ),
        )
        page.goto(f"http://web.archivebox.localhost:{port}{snapshot.get_absolute_url()}")
        if open_files:
            page.get_by_role("button", name=re.compile("^Other files,")).click()
        expect(page.locator("#main-frame")).to_be_visible()
        frame_source = page.locator("#main-frame").get_attribute("src")
        initial_navigations = len(navigations)
        writer.submit(seal).result()
        # Allow two normal polling ticks; neither open view may be replaced.
        page.wait_for_timeout(2200)
        assert len(navigations) == initial_navigations
        assert page.locator("#main-frame").get_attribute("src") == frame_source
        browser.close()
