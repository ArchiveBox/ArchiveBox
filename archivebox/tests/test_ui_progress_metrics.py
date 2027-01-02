"""Real progress polling workload and operational badge integration checks."""

from archivebox.tests import require, user_manager
import gc
import json
import statistics
import time
from datetime import timedelta

import pytest
from django.db import connection
from django.core.cache import cache
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from archivebox.tests.conftest import ADMIN_TEST_HOST, grant, set_machine_config

pytestmark = pytest.mark.django_db(transaction=True)


def test_debug_sql_tracker_survives_collection_refresh(initialized_archive):
    from textwrap import dedent

    from archivebox.tests.conftest import run_archivebox_cmd

    # The tracker installs its query hooks at Django startup. Exercise the real
    # debug configuration, including the refresh started by the admin header.
    script = dedent("""
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from django.core.cache import caches
        from django.db import connections
        from django.test import Client
        from requests_tracker.sql.sql_collector import SQLCollector
        from requests_tracker.sql.sql_tracker import SQLTracker

        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.progressmonitor.collection import _refresh_lock, collection_summary

        assert settings.DEBUG_REQUESTS_TRACKER
        user = get_user_model().objects.create_superuser(username="collector", password="testpassword")
        crawl = Crawl.objects.create(urls="https://docs.archivebox.io/", created_by=user)
        snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
        collector = SQLCollector()
        with SQLTracker(collector) as tracker:
            assert Snapshot.objects.get(pk=snapshot.pk).url == crawl.urls
            assert collection_summary(user) is None
            # Wait for the worker to close its own connection before the next
            # parameterized query, the order that broke snapshot form rendering.
            with _refresh_lock:
                assert collection_summary(user, refresh=False)["snapshots"] == 1
            assert Snapshot.objects.get(pk=snapshot.pk).url == crawl.urls
            assert tracker.database_wrapper is connections["default"]
            assert collector.num_queries == 2
        caches["progress"].clear()
        client = Client(HTTP_HOST="admin.archivebox.localhost:5797")
        client.force_login(user)
        response = client.get(f"/admin/core/snapshot/{snapshot.pk}/change/")
        assert response.status_code == 200 and snapshot.url.encode() in response.content
        print("Verified debug SQL tracking")
    """)
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env={"DEBUG": "True"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Verified debug SQL tracking" in result.stdout


def await_metrics(user, **scope):
    from archivebox.progressmonitor.metrics import progress_metrics

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        metrics = progress_metrics(user, **scope)
        if metrics is not None:
            return metrics
        time.sleep(0.02)
    pytest.fail("Real progress metrics did not populate within five seconds")


def test_metrics_scope_finished_attempts_and_cached_read_only_access(admin_user, crawl, snapshot):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.progressmonitor.metrics import progress_metrics

    cache.clear()
    now = timezone.now()
    Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED, modified_at=now, downloaded_at=now)
    rows = []
    for index, (minutes, status) in enumerate([(40, "sealed"), (80, "sealed"), (10, "started"), (10, "queued"), (10, "sealed")]):
        rows.append(Snapshot.objects.create(crawl=crawl, url=f"https://example.com/metrics-scoped/{index}", status=status))
        Snapshot.objects.filter(pk=rows[-1].pk).update(
            modified_at=now,
            downloaded_at=now - timedelta(minutes=minutes) if index < 2 else None,
        )
    # Public captures are visible to staff regardless of ownership.
    Snapshot.objects.filter(crawl=crawl).update(config={"PERMISSIONS": "private"})
    other = user_manager().create_user(username="other-metrics-owner", is_staff=True)
    other_crawl = Crawl.objects.create(created_by=other, urls="https://example.org/other-metrics")
    other_snapshot = Snapshot.objects.create(crawl=other_crawl, url="https://example.org/other-metrics", status="sealed", downloaded_at=now)
    assert other_snapshot.modified_at >= now

    summary = await_metrics(admin_user)
    assert summary["throughput"] == {"successful": 0, "last_hour": 3, "last_30_minutes": 2}
    system = summary["system"]
    assert system["cpu_count"] > 0
    if "usage_usec" in system:
        assert system["usage_usec"] >= 0 and system["throttled_usec"] >= 0
        assert system["load_avg"] is None and "cpu_percent" not in system
    else:
        assert len(system["load_avg"]) == 3
    assert 0 <= system["memory_available_bytes"] <= system["memory_total_bytes"]
    assert 0 < system["disk_free_bytes"] <= system["disk_total_bytes"]
    assert "storage" not in summary
    from archivebox.progressmonitor.metrics import system_metrics_path

    assert json.loads(system_metrics_path().read_text()) == system
    assert await_metrics(admin_user, crawl_id=str(crawl.pk))["throughput"] == {"successful": 0, "last_hour": 2, "last_30_minutes": 1}
    assert await_metrics(admin_user, snapshot_id=str(snapshot.pk))["throughput"] == {"successful": 0, "last_hour": 1, "last_30_minutes": 1}
    assert await_metrics(other)["throughput"] == {"successful": 0, "last_hour": 1, "last_30_minutes": 1}
    assert await_metrics(other, crawl_id=str(crawl.pk))["throughput"] == {"successful": 0, "last_hour": 0, "last_30_minutes": 0}

    with CaptureQueriesContext(connection) as queries:
        started = time.process_time()
        for _ in range(100):
            assert progress_metrics(admin_user) == summary
        print(f"cached metrics accessor CPU: {(time.process_time() - started) * 10:.3f}ms/call")
    assert len(queries) == 0
    Snapshot.objects.filter(pk=snapshot.pk).update(status="queued", downloaded_at=None)
    assert progress_metrics(admin_user) == summary
    cache.clear()
    assert await_metrics(admin_user)["throughput"] == {"successful": 0, "last_hour": 2, "last_30_minutes": 1}


def test_idle_queues_do_not_light_up_admin_progress(client, admin_user, snapshot):
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import RESCAN_WORKER_TYPE, job_queue, enqueue_filesystem_background_job

    Process.current()
    snapshot.write_index_jsonl()
    enqueue_filesystem_background_job(RESCAN_WORKER_TYPE, [str(snapshot.output_dir)])
    assert any(row["queued"] and row["label"] == "Reading changes from disk" for row in job_queue.rows())
    client.force_login(admin_user)
    response = client.get("/progress.json?poll=1&tree=0", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json()["filesystem_background_jobs"] == []


def test_progress_uses_frozen_plugin_selection_without_worker_cache(client, admin_user, crawl, snapshot):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.plugins.discovery import get_enabled_plugins, get_plugin_catalog

    catalog = get_plugin_catalog()
    now = timezone.now()
    Crawl.objects.filter(pk=crawl.pk).update(status="started", config={"PLUGINS": ",".join(catalog.keys())})
    Snapshot.objects.filter(pk=snapshot.pk).update(status="started", retry_at=now + timedelta(minutes=5))
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status="succeeded",
        start_ts=now,
        end_ts=now,
    )
    client.force_login(admin_user)
    response = client.get("/progress.json", {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
    row = response.json()["active_crawls"][0]["active_snapshots"][0]
    # Explicitly selecting every plugin includes opt-in hooks omitted by
    # the catalog's default selection.
    assert row["total_plugins"] == sum(len(plugin.filter_hooks("Snapshot")) for plugin in catalog.values())
    assert row["completed_plugins"] == 1
    assert row["progress"] == 100 // row["total_plugins"]

    # The default selection is stored as an empty string. A different
    # node serving the next poll must know what still has to run.
    config = {**crawl.config, "PLUGINS": ""}
    Crawl.objects.filter(pk=crawl.pk).update(config=config)
    response = client.get("/progress.json", {"snapshot_id": str(snapshot.pk)}, HTTP_HOST=ADMIN_TEST_HOST)
    row = response.json()["active_crawls"][0]["active_snapshots"][0]
    expected = len(catalog.hooks("Snapshot", names=get_enabled_plugins(config=config)))
    assert expected > 1
    assert row["total_plugins"] == expected
    assert row["progress"] == 100 // expected


def test_navigation_failures_count_pages_once(admin_user, snapshot):
    from archivebox.core.models import ArchiveResult, Snapshot

    now = timezone.now()
    Snapshot.objects.filter(pk=snapshot.pk).update(status="sealed", downloaded_at=now)
    for plugin, hook in [("chrome", "30_chrome_navigate"), ("screenshot", "50_screenshot"), ("dom", "51_dom")]:
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            hook_name=f"on_Snapshot__{hook}",
            status="failed",
            start_ts=now,
            end_ts=now,
        )
    cache.clear()
    rate = await_metrics(admin_user, snapshot_id=str(snapshot.pk))["throughput"]
    assert rate == {"successful": 0, "last_hour": 1, "last_30_minutes": 1, "navigation_failures": 1}


def test_live_system_stats_reads_real_counters_without_database(tmp_path):
    from archivebox.machine.detect import get_host_stats
    from django_machine_process.detect import cgroup_paths, cpu_load_percent, get_live_system_stats
    from archivebox.workers.resource_admission import resource_admission
    import psutil

    with CaptureQueriesContext(connection) as queries:
        node = get_host_stats(tmp_dir=str(tmp_path))
        first = get_live_system_stats(tmp_path)
        # A real file write and OS flush provide work between real counter samples.
        import os

        with (tmp_path / "io-sample").open("wb") as stream:
            stream.write(b"archivebox-progress-metrics" * 4096)
            stream.flush()
            os.fsync(stream.fileno())
        second = get_live_system_stats(tmp_path, previous=first)
    assert len(queries) == 0
    assert node["cpu_capacity"] == resource_admission.cpu_capacity()
    assert round(cpu_load_percent(26, 24)) == 108
    assert cpu_load_percent(2, 2.5) == 80
    assert first["cpu_capacity"] == second["cpu_capacity"] == node["cpu_capacity"]
    if (cgroup_paths()[0] / "cpu.max").exists():
        assert first["load_avg"] is None and "cpu_percent" not in first
        delta = sum(second[key] - first[key] for key in ("usage_usec", "throttled_usec"))
        assert second["load_avg"][0] == delta / ((second["sampled_at"] - first["sampled_at"]) * 1_000_000)
    else:
        assert first["cpu_percent"] == 100 * first["load_avg"][0] / first["cpu_capacity"]
    assert second["cpu_percent"] == 100 * second["load_avg"][0] / second["cpu_capacity"]
    assert node["disk_tmp_free_gb"] <= psutil.disk_usage(str(tmp_path)).total / 1024**3 + 0.001
    assert node["disk_tmp_free_gb"] >= 0
    assert all(0 <= value <= 100 for value in node["pressure_percent"].values())
    assert second["sampled_at"] > first["sampled_at"]
    io = second["io"]
    assert isinstance(io["operations_per_second"], int) and io["operations_per_second"] >= 0
    assert io["bytes_per_second"] >= 0
    assert io["path"] == str(tmp_path)
    mount = max((p for p in psutil.disk_partitions(all=True) if tmp_path.is_relative_to(p.mountpoint)), key=lambda p: len(p.mountpoint))
    assert io["filesystem"] == mount.fstype
    assert io["mountpoint"] == mount.mountpoint
    if mount.device.startswith("/dev/") and mount.device.removeprefix("/dev/") in psutil.disk_io_counters(perdisk=True):
        assert io["device"] == mount.device
    assert second["memory_total_bytes"] > 0


def test_progress_metrics_are_admin_only(client, admin_user, snapshot):
    from archivebox.core.models import Snapshot

    cache.clear()
    Snapshot.objects.filter(pk=snapshot.pk).update(permissions="public", config={"PERMISSIONS": "public"})
    response = client.get("/progress.json", {"snapshot_id": str(snapshot.pk), "metrics": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200, response.content
    assert "metrics" not in response.json()
    assert "server_hostname" not in response.json()
    client.force_login(admin_user)
    response = client.get("/progress.json", {"snapshot_id": str(snapshot.pk), "metrics": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200, response.content
    assert "metrics" in response.json()
    assert response.json()["server_hostname"]
    assert "metrics" not in client.get("/progress.json", HTTP_HOST=ADMIN_TEST_HOST).json()


def test_recent_capture_nodes(admin_user, crawl):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_ui_admin_links import _create_machine

    cache.clear()
    first, second, idle = (_create_machine() for _ in range(3))
    Process.objects.create(machine=idle, process_type="hook", created_at=timezone.now() - timedelta(minutes=6))
    Process.objects.create(machine=idle, process_type="server")
    for _ in range(2):
        Process.objects.create(machine=first, process_type="hook")
    assert await_metrics(admin_user)["nodes"] is None
    Process.objects.create(machine=second, process_type="binary")
    Machine.objects.filter(pk__in=[first.pk, second.pk]).update(
        stats={"sampled_at": time.time(), "cpu_count": 4, "cpu_load": [1, 2, 3], "mem_virt_used_pct": 50, "disk_data_free_gb": 25},
    )
    cache.clear()
    # Multiple HTML plugins, old captures, and error pages must not inflate a
    # node's hourly rate. The serving host need not be the capture host.
    pages_by_age = {}
    for index, (machine, age, failed) in enumerate([(first, 5, False), (second, 1, True), (second, 61, False)]):
        now = timezone.now()
        page = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://archivebox.io/?page={index}",
            status="sealed",
            downloaded_at=now - timedelta(minutes=age),
        )
        pages_by_age[age] = page
        for plugin in ("dom", "wget"):
            ArchiveResult.objects.create(
                snapshot=page,
                plugin=plugin,
                hook_name=f"on_Snapshot__{plugin}",
                status="succeeded",
                process=Process.objects.create(machine=machine, process_type="hook"),
                output_size=512,
                start_ts=now,
                end_ts=now,
            )
        if failed:
            ArchiveResult.objects.create(
                snapshot=page,
                plugin="chrome",
                hook_name="on_Snapshot__30_chrome_navigate",
                status="failed",
                start_ts=now,
                end_ts=now,
            )
    summary = await_metrics(admin_user)
    assert summary["nodes"]["label"] == "2 nodes healthy"
    assert summary["throughput"]["successful"] == 1
    assert sorted(row["urls"] for row in summary["nodes"]["rows"]) == [0, 1]
    assert all("ram" not in row for row in summary["nodes"]["rows"])
    scoped = await_metrics(admin_user, snapshot_id=str(pages_by_age[61].pk))
    assert all(row["urls"] == 0 for row in scoped["nodes"]["rows"])
    Machine.objects.filter(pk=first.pk).update(
        stats={
            "sampled_at": time.time(),
            "cpu_count": 24,
            "cpu_capacity": 2.5,
            "cpu_load": [1, 2, 8],
            "mem_virt_used_pct": 50,
            "pressure_percent": {"memory": 96},
            "disk_data_free_gb": 15,
            "disk_tmp_free_gb": 0.5,
        },
    )
    cache.clear()
    nodes = await_metrics(admin_user)["nodes"]
    assert nodes["healthy"] == 1 and nodes["warning"]
    row = next(row for row in nodes["rows"] if row["urls"] == 1)
    assert row["ram"] == 96 and row["cores"] == 2.5 and row["disk"] == 0.5
    assert set(row["warnings"]) == {"ram", "cpu", "disk"}
    Machine.objects.filter(pk=first.pk).update(
        stats={"sampled_at": time.time(), "cpu_count": 4, "cpu_load": [1, 2, 3], "mem_virt_used_pct": 50, "disk_data_free_gb": 25},
    )
    Machine.objects.filter(pk=second.pk).update(stats={"sampled_at": time.time() - 360})
    cache.clear()
    nodes = await_metrics(admin_user)["nodes"]
    assert nodes["label"] == "1/2 nodes healthy | 1 stale stats"
    assert not nodes["warning"]


def test_progress_recognizes_idle_peer_until_heartbeat_expires(admin_client, admin_user):
    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_ui_admin_links import _create_machine
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    local, peer = Machine.current(), _create_machine()
    Process.objects.create(machine=local, process_type="hook")
    runner = Process.objects.create(machine=peer, process_type="orchestrator", worker_type=RUNNER_ACTIVE_WORKER_TYPE, status="running")
    for live in (True, False):
        if not live:
            Process.objects.filter(pk=runner.pk).update(modified_at=timezone.now() - timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS + 1))
        cache.clear()
        for params in ({}, {"poll": 1, "tree": 0}):
            payload = admin_client.get("/progress.json", params, HTTP_HOST=ADMIN_TEST_HOST).json()
            assert payload["orchestrator_running"] is live
            assert payload["orchestrator_pid"] is None
        assert bool(await_metrics(admin_user)["nodes"]) is live


def test_browser_reuses_telemetry_between_real_samples(admin_user, crawl, live_server, browser_runtime, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import parse_qs, urlsplit
    from django.db import connections
    from playwright.sync_api import expect, sync_playwright
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_ui_admin_links import _create_machine

    Snapshot.objects.create(crawl=crawl, url="https://example.com/metrics-cadence", status="sealed", downloaded_at=timezone.now())
    port = urlsplit(live_server.url).port
    machine = Machine.current()
    machine.config = {**(machine.config or {}), "BASE_URL": f"http://archivebox.localhost:{port}"}
    machine.save(update_fields=["config"])
    peer = _create_machine()
    stats = {
        "sampled_at": time.time(),
        "cpu_count": 24,
        "cpu_capacity": 4,
        "cpu_load": [1, 2, 3.2],
        "mem_virt_used_pct": 50,
        "pressure_percent": {"memory": 0.5},
        "disk_tmp_free_gb": 7.5,
    }
    for node, name, free in [(machine, "lime", 25), (peer, "lemon", 0.5)]:
        Machine.objects.filter(pk=node.pk).update(stats={**stats, "node": name, "disk_data_free_gb": free})
        Process.objects.create(machine=node, process_type="hook")
    cache.clear()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        try:
            page = browser.new_page()
            page.goto(f"http://admin.archivebox.localhost:{port}/admin/login/?next=/admin/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.locator('input[type="submit"]').click()
            page.wait_for_url("**/admin/")
            storage = page.locator("#metric-storage")
            nodes = storage.locator("#metric-nodes")
            expect(nodes).to_be_visible()
            expect(nodes).to_have_text("2")
            expect(storage.locator("#metric-size")).to_be_hidden()
            expect(storage.locator("svg:visible")).to_have_count(1)
            assert "warning" in require(nodes.get_attribute("class")).split()
            assert "test-host" in require(nodes.get_attribute("aria-label"))
            tooltip = page.locator("#metric-nodes-tooltip")
            nodes.hover()
            expect(tooltip).to_be_visible()
            expect(tooltip).to_contain_text("1/2 nodes healthy | 1 low disk")
            expect(tooltip).not_to_contain_text("Live runners")
            expect(tooltip.locator("thead th")).to_have_text(["Hostname", "URLs/hr", "RAM %", "CPU", "Local disk space free"])
            rows = tooltip.locator("tbody tr")
            expect(rows).to_have_count(2)
            healthy = rows.filter(has_text=machine.hostname)
            expect(healthy.locator("th")).to_have_text(machine.hostname)
            expect(healthy.locator("td")).to_have_text(["0", "1%", "3.2 / 4", "7.5 GiB"])
            expect(healthy.locator(".error")).to_have_count(0)
            low = rows.filter(has_text="test-host")
            expect(low).to_have_css("background-color", "rgb(255, 244, 204)")
            expect(low.locator("td.error")).to_have_text("0.5 GiB")
            expect(low.locator("td.error")).to_have_css("background-color", "rgb(254, 226, 226)")
            tooltip.screenshot(path=str(tmp_path / "node-tooltip.png"))
            expect(page.locator("#metric-throughput")).to_be_hidden()
            page.locator("#progress-collapse").hover()
            expect(tooltip).to_be_hidden()
            nodes.focus()
            expect(tooltip).to_be_visible()
            nodes.press("Escape")
            expect(tooltip).to_be_hidden()
            page.locator("#progress-monitor .header-bar").screenshot(path=str(tmp_path / "nodes.png"))
            before = storage.text_content()
            page.evaluate("""() => {
                window.telemetryMutations = 0;
                window.telemetryObserver = new MutationObserver(records => window.telemetryMutations += records.length);
                for (const id of ['throughput', 'storage']) {
                    window.telemetryObserver.observe(document.querySelector(`#metric-${id} .metric-text`), {childList: true, subtree: true, characterData: true});
                }
            }""")
            with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json") as poll:
                pass
            response = poll.value
            assert "metrics" not in parse_qs(urlsplit(response.url).query)
            payload = response.json()
            assert "metrics" not in payload and "collection" not in payload
            assert payload["server_hostname"]
            assert "snapshots_queued" in payload
            page.evaluate("() => new Promise(requestAnimationFrame)")
            assert storage.text_content() == before
            assert page.evaluate("window.telemetryMutations") == 0
            assert "seconds ago" in require(page.locator("#metric-throughput").get_attribute("title"))
            first_sample = json.loads(require(page.locator("#metric-throughput").get_attribute("data-sample-times")))[0]

            def queue_capture():
                try:
                    return Snapshot.objects.create(
                        crawl_id=crawl.pk,
                        url="https://example.com/queued-during-telemetry-interval",
                        status="queued",
                    ).pk
                finally:
                    connections.close_all()

            # Playwright owns an event loop on this thread. Real collection
            # writes happen on a separate producer connection, as with a crawl.
            with ThreadPoolExecutor(max_workers=1) as producer:
                assert producer.submit(queue_capture).result()
            # Let the real minute-long sample expire. Capture polls must keep
            # flowing without telemetry, then deliver a new OS/throughput sample.
            quiet_polls = 1
            saw_new_queued_capture = False
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline:
                with page.expect_response(lambda response: urlsplit(response.url).path == "/progress.json") as poll:
                    pass
                payload = poll.value.json()
                saw_new_queued_capture |= payload.get("snapshots_queued") == 1
                if "metrics" not in parse_qs(urlsplit(poll.value.url).query):
                    quiet_polls += 1
                    assert "metrics" not in payload
                elif (payload.get("metrics") or {}).get("system", {}).get("sampled_at", 0) > first_sample:
                    assert payload["metrics"]["throughput"]["last_hour"] == 1
                    system = payload["metrics"]["system"]
                    io = system["io"]
                    assert system["cpu_percent"] == 100 * system["load_avg"][0] / system["cpu_capacity"]
                    slow = (io["mean_io_ms"] or 0) > 20 and (io["busy_percent"] or 0) > 90
                    for name, visible in {
                        "cpu": system["cpu_percent"] > 90,
                        "ram": system["memory_available_bytes"] < system["memory_total_bytes"] / 10
                        or system.get("container_memory_available_bytes", 0) < system.get("container_memory_limit_bytes", 0) / 10,
                        "disk": system["disk_free_bytes"] < system["disk_total_bytes"] / 10,
                        "io-delay": slow,
                    }.items():
                        badge = page.locator(f"#metric-{name}")
                        expect(badge).to_have_js_property("hidden", not visible)
                        if visible:
                            assert {"warning", "error"} & set(require(badge.get_attribute("class")).split())
                    iops = page.locator("#metric-iops")
                    expect(iops).to_have_attribute("data-sample-times", json.dumps([system["sampled_at"]]))
                    show_iops = (io["busy_percent"] or 0) >= 90 and io["operations_per_second"] < 1000
                    expect(iops).to_have_js_property("hidden", not show_iops)
                    if show_iops:
                        expect(iops).to_have_text(f"{io['operations_per_second']} IOPS")
                        assert ("warning" in require(iops.get_attribute("class")).split()) is slow
                        title = require(iops.get_attribute("title"))
                        assert io["path"] in title and io["filesystem"] in title
                        assert (io["device"] or "Host") in title
                        assert ("20 ms" in title and "90%" in title) is slow
                    break
            else:
                pytest.fail("The browser did not receive a fresh real telemetry sample after one minute")
            assert quiet_polls >= 5
            assert saw_new_queued_capture
            assert page.evaluate("window.telemetryMutations") > 0
        finally:
            browser.close()


def test_large_crawl_cached_progress_workload(client, admin_user, crawl):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    cache.clear()
    now = timezone.now()
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://example.com/metrics/{index}",
                timestamp=str(now.timestamp() + index),
                status=Snapshot.StatusChoices.SEALED
                if index < 23
                else Snapshot.StatusChoices.STARTED
                if index == 23
                else Snapshot.StatusChoices.QUEUED,
                downloaded_at=now - timedelta(minutes=index * 2) if index < 23 else None,
                output_size=1024 if index < 23 else 0,
            )
            for index in range(5000)
        ],
    )
    client.force_login(admin_user)
    response = None
    for _ in range(10):
        response = client.get("/progress.json", {"collection": "1", "metrics": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content
        time.sleep(0.02)

    await_metrics(admin_user)
    # Collect cycles left by setup and earlier tests before starting the clock.
    # Otherwise one poll can pay for a full collection of the worker's heap.
    gc.collect()
    elapsed = {False: [], True: []}
    cpu = {False: [], True: []}
    query_count = 0
    wrote = False

    def count_query(execute, sql, params, many, context):
        nonlocal query_count, wrote
        query_count += 1
        wrote |= sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        return execute(sql, params, many, context)

    # Count SQL without the debug cursor's cumulative formatted query log:
    # retaining thousands of test-only records skews timed cyclic GC.
    with connection.execute_wrapper(count_query):
        for index in range(100):
            # Alternate order each pair to balance CPU scheduling/cache noise.
            for enabled in (True, False) if index % 2 else (False, True):
                params = {"collection": "1", **({"metrics": "1"} if enabled else {})}
                started, cpu_started = time.perf_counter(), time.process_time()
                response = client.get("/progress.json", params, HTTP_HOST=ADMIN_TEST_HOST)
                elapsed[enabled].append((time.perf_counter() - started) * 1000)
                cpu[enabled].append((time.process_time() - cpu_started) * 1000)
                assert response.status_code == 200, response.content
                payload = response.json()
                assert ("metrics" in payload) is enabled
                assert payload["snapshots_queued"] == 4976
                # "Active" counts captures with a live hook process; this
                # STARTED row has none (e.g. interrupted), so it is not active.
                assert payload["snapshots_active"] == 0
                assert payload["active_crawls"][0]["completed_snapshots"] == 23
    assert not wrote
    assert query_count <= 22 * 200
    assert response is not None
    print(
        "large crawl poll benchmark "
        + json.dumps(
            {
                "requests": 200,
                "queries_per_request": query_count / 200,
                "without_metrics": {"wall_median_ms": statistics.median(elapsed[False]), "cpu_mean_ms": statistics.mean(cpu[False])},
                "with_metrics": {"wall_median_ms": statistics.median(elapsed[True]), "cpu_mean_ms": statistics.mean(cpu[True])},
                "added_cpu_percent": 100 * (statistics.mean(cpu[True]) / statistics.mean(cpu[False]) - 1),
                "bytes": len(response.content),
            },
        ),
    )
    assert statistics.mean(cpu[True]) <= 1.10 * statistics.mean(cpu[False])


@pytest.mark.parametrize(
    ("active", "queued", "completed", "label"),
    [
        (1, 15, 60, "1 - 15 queued (~15min)"),
        (1, 0, 62, "1 active"),
        (1, 0, 63, "1 active"),
        (1, 15, 290, "1 - 15 queued (~4min)"),
        (1, 870, 60, "1 - 870 queued (~14hr 30min)"),
        (1, 1501, 60, "1 - 1,501 queued (~1d 1hr 1min)"),
        (0, 15, 56, "15 queued (~17min)"),
        (0, 15, 0, "15 queued"),
        (1, 0, 60, "1 active"),
        (0, 0, 2, ""),
    ],
)
def test_queue_eta_from_real_completion_rate(admin_user, crawl, live_server, browser_runtime, active, queued, completed, label):
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine, Process

    now = timezone.now()
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://archivebox.io/tests/?eta={index}",
                timestamp=str(now.timestamp() + index),
                status="sealed" if index < completed else "queued",
                downloaded_at=now - timedelta(minutes=5) if index < completed else None,
            )
            for index in range(completed + queued)
        ],
    )
    if active:
        capture = Snapshot.objects.create(crawl=crawl, url="https://archivebox.io/tests/", status="started")
        Process.objects.create(
            machine=Machine.current(),
            process_type="binary",
            pwd=str(capture.output_dir),
            status="running",
            started_at=now,
        )
    # An error page can still save HTML. Several successful outputs on one
    # page count once, and the failed loads only advance the queue ETA.
    ArchiveResult.objects.bulk_create(
        [
            ArchiveResult(
                snapshot=row,
                plugin=plugin,
                hook_name=f"on_Snapshot__{hook}",
                status="succeeded",
                output_size=size,
                start_ts=row.downloaded_at,
                end_ts=row.downloaded_at,
            )
            for i, row in enumerate(snapshots[:completed])
            for plugin, hook, size in [
                ("singlefile", "50_singlefile", 8192),
                ("dom", "51_dom", 500),
                *([("chrome", "30_chrome_navigate", 0)] if i >= 2 else []),
            ]
        ],
    )
    for snapshot in snapshots[: min(completed, 2)]:
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="chrome",
            hook_name="on_Snapshot__30_chrome_navigate",
            status="failed",
            start_ts=snapshot.downloaded_at,
            end_ts=snapshot.downloaded_at,
        )
    cache.clear()
    throughput = await_metrics(admin_user)["throughput"]
    assert throughput["last_hour"] == completed
    successful = max(0, completed - 2)
    assert throughput["successful"] == successful
    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}")
    origin = f"http://admin.archivebox.localhost:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=[*browser_runtime["chrome_args"], "--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        try:
            page = browser.new_page()
            page.goto(f"{origin}/admin/login/")
            page.locator("#id_username").fill(admin_user.username)
            page.locator("#id_password").fill("testpassword")
            page.locator('input[type="submit"]').click()
            page.wait_for_url(f"{origin}/admin/")
            expect(page.locator("#orchestrator-text")).to_have_text(label)
            expect(page.locator("#metric-status")).to_have_js_property("hidden", not label)
            rate = page.locator("#metric-throughput")
            if active and successful:
                expect(rate).to_be_visible()
                hourly = f"{successful} URLs/hr"
                interval = f"~{int(3600 / successful + 0.5)}s/URL"
                expect(rate).to_have_text(hourly if successful > 60 else interval)
                rate.hover()
                assert (interval if successful > 60 else hourly) in require(rate.get_attribute("title"))
            else:
                expect(rate).to_be_hidden()
                expect(rate).to_have_text("")
            if completed:
                assert f"{completed} attempts, 2 Chrome navigation failures" in require(rate.get_attribute("title"))
                assert "stale" not in require(rate.get_attribute("class")).split()
        finally:
            browser.close()


def test_monitor_poll_shares_tree_and_keeps_background_queries_cheap(client, admin_user, crawl, snapshot):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections
    from django.test import Client
    from archivebox.core.models import Snapshot

    cache.clear()
    Snapshot.objects.filter(pk=snapshot.pk).update(config={**snapshot.config, "PERMISSIONS": "private"})
    client.force_login(admin_user)
    with CaptureQueriesContext(connection) as cold:
        heartbeat = client.get("/progress.json", {"poll": 1, "background": 1}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert heartbeat["is_admin"] and "orchestrator_running" in heartbeat
    assert "active_crawls" not in heartbeat and "snapshots_queued" not in heartbeat
    assert all("core_archiveresult" not in q["sql"] and "COUNT(" not in q["sql"].upper() for q in cold)
    barrier = Barrier(10)

    def poll(_):
        viewer = Client()
        viewer.cookies.update(client.cookies)
        try:
            barrier.wait()
            with CaptureQueriesContext(connection) as queries:
                response = viewer.get("/progress.json", {"poll": 1}, HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 200
            return response.content, any("core_archiveresult" in q["sql"] for q in queries)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=10) as pool:
        samples = list(pool.map(poll, range(10)))
    assert sum(built for body, built in samples) == 1
    assert len({body for body, built in samples}) == 1
    full = json.loads(samples[0][0])
    assert str(crawl.pk) in {c["id"] for c in full["active_crawls"]}
    with CaptureQueriesContext(connection) as warm:
        compact = client.get("/progress.json", {"tree": 0, "poll": 1}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert compact["snapshots_queued"] == full["snapshots_queued"]
    assert "active_crawls" not in compact
    assert all("core_archiveresult" not in q["sql"] and "COUNT(" not in q["sql"].upper() for q in warm)
    staff = Client()
    viewer = user_manager().create_user(username="other-progress-viewer", is_staff=True)
    staff.force_login(viewer)
    assert staff.get("/progress.json", {"poll": 1}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    grant(viewer, "core.view_snapshot", "crawls.view_crawl")
    scoped = staff.get("/progress.json", {"poll": 1}, HTTP_HOST=ADMIN_TEST_HOST).json()
    assert scoped["active_crawls"] == [] and scoped["snapshots_queued"] == 0
    # The same URL must recheck current snapshot permissions even on a cache hit.
    Snapshot.objects.filter(pk=snapshot.pk).update(config={**snapshot.config, "PERMISSIONS": "public"})
    guest = Client()
    params = {"poll": 1, "snapshot_id": str(snapshot.pk)}
    public = guest.get("/progress.json", params, HTTP_HOST=ADMIN_TEST_HOST)
    assert public.status_code == 200 and not public.json()["is_admin"]
    Snapshot.objects.filter(pk=snapshot.pk).update(config={**snapshot.config, "PERMISSIONS": "private"})
    assert guest.get("/progress.json", params, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    cache.clear()
