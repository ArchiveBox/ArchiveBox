#!/usr/bin/env python3
# ci-runner: hosted
# This measures memory before admitting parallel captures. The shared host
# can hit the reserve and stop Chrome before the first measurement finishes.
"""Integration tests for recursive crawling functionality."""

import asyncio
import json
import os
import subprocess
import time
import re
from datetime import datetime, timezone

import pytest

from abx_dl.events import SnapshotCompletedEvent, SnapshotEvent
from archivebox.base_models.models import get_or_create_system_user_pk
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.tests.conftest import run_archivebox_cmd
from archivebox.tests.test_crawl_memory_admission import fresh_memory_history as fresh_memory_history

from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.workers.resource_admission import IO_FULL_STALL_PERCENT, IO_SATURATION_PERCENT
from archivebox.workers.runner import CrawlRunner

pytestmark = pytest.mark.django_db(transaction=True)


def assert_explained_serial_admission(stderr, crawl_id, starts):
    """Require a measured reason for launching serially with two captures due."""
    pressure_reason = r"(?:(?:cpu|memory|io) stalls|cpu quota throttling)"
    pressure_times = [
        datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        for source, suffix in (
            ("runner", ""),
            ("resource_admission", r" \(active=\d+ slots=0 adaptive=\d+\)"),
        )
        for stamp in re.findall(
            rf"\[([^]\n]+)\] WARNING archivebox.workers.{source} Capture admission deferred for crawl {re.escape(crawl_id)}: "
            rf"{pressure_reason}(?:, {pressure_reason})*{suffix}$",
            stderr,
            re.M,
        )
    ]
    decisions = [
        (
            datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc),
            int(adaptive),
            int(active),
            int(slots),
            int(cost),
            int(available),
            parallel,
            io_avg,
        )
        for stamp, adaptive, active, slots, cost, available, parallel, io_avg in re.findall(
            r"\[([^]\n]+)\] INFO archivebox.workers.resource_admission Snapshot admission decision: "
            r"configured=3 adaptive=(\d+) active=(\d+) slots=(\d+) observed_cost=(\d+) available=(\d+) "
            r"active_memory=(?:None|\d+) parallel_available=(None|\d+) pressure=(?:none|"
            r"io stalls io_psi_scope=(?:nearest_cgroup|ancestor_cgroup|host) io_full_avg10=(\d+\.\d+)"
            r"(?: io_full_delta_us=\d+ io_full_interval_us=\d+)?)$",
            stderr,
            re.M,
        )
    ]
    assert starts and decisions, stderr
    # The CLI log only has whole seconds. Start with the final capture so a
    # decision for the next batch in the same second cannot be reused by an
    # earlier capture. Preserve distinct records even when stamps coincide.
    remaining_decisions = reversed(decisions)
    for captures_remaining, started in enumerate(sorted(starts, reverse=True), start=1):
        matching = next((decision for decision in remaining_decisions if decision[0] <= started), None)
        assert matching is not None, (started, stderr)
        decision, adaptive, active, slots, cost, available, parallel, io_avg = matching
        assert active == 0 and 1 <= slots <= adaptive <= 3 and cost > 0 and available >= slots * cost, (started, stderr)
        # Partial I/O stalls admit exactly one idle capture. Full saturation
        # must still defer it, and ordinary disk activity cannot explain it.
        if io_avg:
            assert IO_FULL_STALL_PERCENT <= float(io_avg) < IO_SATURATION_PERCENT, (started, stderr)
            assert adaptive == slots == 1 and parallel == "None", (started, stderr)
        # The direct runner cannot start two captures if only one remains.
        if captures_remaining == 1:
            continue
        after_pressure = adaptive == 1 and any(
            pressure <= decision and 0 <= (started - pressure).total_seconds() < 10 for pressure in pressure_times
        )
        memory_available = min(available, int(parallel)) if parallel != "None" else available
        assert slots == 1 and (io_avg or after_pressure or memory_available < 2 * cost), (started, stderr)


@pytest.mark.timeout(600)
def test_direct_url_crawl_measures_first_snapshot_before_parallel_admission(
    initialized_archive,
    recursive_test_site,
    cached_abxpkg_lib_dir,
):
    """A real three-URL capture must not launch all Chrome hook trees at once."""
    urls = [recursive_test_site["root_url"], *recursive_test_site["child_urls"][:2]]
    env = os.environ.copy()
    env.update(
        {
            "TZ": "UTC",
            "USE_COLOR": "false",
            "SHOW_PROGRESS": "false",
            "URL_ALLOWLIST": r"127\.0\.0\.1[:/].*",
            "ABXPKG_LIB_DIR": str(cached_abxpkg_lib_dir),
            "CHROME_HEADLESS": "true",
            "CHROME_SANDBOX": "false",
            "CHROME_ISOLATION": "crawl",
            "CRAWL_MAX_CONCURRENT_SNAPSHOTS": "3",
            "TIMEOUT": "90",
        },
    )
    result = run_archivebox_cmd(
        ["add", "--parser=url_list", "--plugins=chrome,wget,screenshot", "--tag=measured-admission", *urls],
        cwd=initialized_archive,
        env=env,
        timeout=600,
    )
    assert result.returncode == 0, result.stderr or result.stdout

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get(tags_str="measured-admission")
        snapshots = list(Snapshot.objects.filter(crawl=crawl).order_by("created_at"))
        hook_intervals = list(
            Process.objects.filter(
                process_type=Process.TypeChoices.HOOK,
                archiveresult__snapshot__crawl=crawl,
            )
            .values_list("archiveresult__snapshot_id", "started_at", "ended_at")
            .distinct(),
        )

    assert len(snapshots) == 3
    assert all(snapshot.status == Snapshot.StatusChoices.SEALED and snapshot.downloaded_at for snapshot in snapshots)
    first_id = snapshots[0].id
    first_end = snapshots[0].downloaded_at
    later_starts = [started for snapshot_id, started, _ended in hook_intervals if snapshot_id != first_id and started]
    assert later_starts and first_end <= min(later_starts), hook_intervals
    measurements = [
        datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        for stamp in re.findall(
            r"\[([^]\n]+)\] INFO archivebox.workers.runner Snapshot admission: concurrency limit=3, observed memory cost=[1-9]\d* bytes",
            result.stderr,
        )
    ]
    assert measurements and min(measurements) <= min(later_starts), result.stderr
    later_intervals = [
        (snapshot_id, started, ended) for snapshot_id, started, ended in hook_intervals if snapshot_id != first_id and started and ended
    ]
    overlapping = any(
        left_id != right_id and left_start < right_end and right_start < left_end
        for index, (left_id, left_start, left_end) in enumerate(later_intervals)
        for right_id, right_start, right_end in later_intervals[index + 1 :]
    )
    if not overlapping:
        # A shared host can have memory for one capture without having enough
        # for two after reserving RAM for HTTP. The scheduler-yield test
        # separately requires overlap; unexplained serialization fails here.
        starts = [min(start for sid, start, _end in later_intervals if sid == snapshot.id) for snapshot in snapshots[1:]]
        assert_explained_serial_admission(result.stderr, str(crawl.id), starts)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("heavy_overlap", [False, True])
def test_parallel_capture_growth_is_not_reused_as_one_snapshot_cost(tmp_path, heavy_overlap, fresh_memory_history, caplog):
    crawl = Crawl.objects.create(
        urls="\n".join(f"https://example.com/admission/{index}" for index in range(3)),
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshots = []
    for index, url in enumerate(crawl.get_urls_list()):
        snapshot = Snapshot.objects.create(crawl=crawl, url=url)
        source = snapshot.output_dir / "staticfile" / "links.txt"
        source.parent.mkdir(parents=True)
        source.write_text(f"https://example.com/saved/{index}\n")
        snapshots.append(snapshot)
    snapshot_ids = [str(snapshot.id) for snapshot in snapshots]
    runner = CrawlRunner(crawl, selected_plugins=["parse_txt_urls"], show_progress=False)
    children = {}
    measurements = []
    size = 96 * 1024 * 1024
    overlap_started = asyncio.Event()
    overlap_failures = []

    async def observe(event: SnapshotEvent) -> None:
        index = snapshot_ids.index(event.snapshot_id)
        previous_cost = runner._observed_snapshot_cost
        # Real allocations expose the accounting error independently of how
        # much RAM the installed parser happens to need on this platform.
        allocation_size = size * (5 if index == 3 else 3 if heavy_overlap and index == 2 else 1)
        child = subprocess.Popen(
            [
                "uv",
                "run",
                "python",
                "-c",
                "import sys; data=bytearray(int(sys.argv[1])); print(len(data), flush=True); sys.stdin.read()",
                str(allocation_size),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        children[event.snapshot_id] = child
        assert child.stdout is not None
        assert child.stdout.readline().strip() == str(allocation_size)
        await runner._observe_snapshot_memory()
        measurements.append(
            {"index": index, "active_allocations": len(children), "previous_cost": previous_cost, "cost": runner._observed_snapshot_cost},
        )
        # The parser is too fast to guarantee overlap: real CI pressure can
        # temporarily reduce admission to one slot. Keep both pair allocations
        # alive until the projected scheduler admits both captures.
        # Each SnapshotEvent has its own serial handler chain, so awaiting
        # here leaves the scheduler and the other capture free to proceed.
        # Never hold the first capture: it must finish to establish warmup cost.
        # DB preparation can reorder their events; either member may arrive first.
        if index in (1, 2):
            if all(snapshot_id in children for snapshot_id in snapshot_ids[1:3]):
                overlap_started.set()
            try:
                await asyncio.wait_for(overlap_started.wait(), timeout=20)
            except TimeoutError:
                from archivebox.workers.resource_admission import resource_admission

                overlap_failures.append(
                    f"Parallel memory fixture did not overlap: active_allocations={len(children)}, "
                    f"capture_headroom={resource_admission.memory_headroom()}, "
                    f"http_headroom={resource_admission.http_memory_headroom()}, "
                    f"observed_cost={runner._observed_snapshot_cost}",
                )
                raise AssertionError(overlap_failures[-1]) from None

    async def release(event: SnapshotCompletedEvent) -> None:
        await runner._observe_snapshot_memory()
        child = children.pop(event.snapshot_id)
        assert child.stdin is not None
        child.stdin.close()
        assert child.wait(timeout=10) == 0

    runner.bus.on(SnapshotEvent, observe)
    runner.bus.on(SnapshotCompletedEvent, release)
    try:
        asyncio.run(runner.run())
    finally:
        for child in children.values():
            assert child.stdin is not None
            child.stdin.close()
            assert child.wait(timeout=10) == 0
    assert not overlap_failures, overlap_failures
    assert Snapshot.objects.filter(crawl=crawl, status="sealed").count() == 3
    assert ArchiveResult.objects.filter(snapshot__crawl=crawl, plugin="parse_txt_urls", status="succeeded").count() == 3

    # A separate one-snapshot crawl guarantees an isolated heavier sample.
    # Depending on a fourth fast parser to fall into its own batch races the
    # same adaptive admission that this integration test must keep enabled.
    from archivebox.workers.resource_admission import resource_admission

    learned_before_heavy = resource_admission.observed_snapshot_cost
    heavy_crawl = Crawl.objects.create(
        urls="https://example.com/admission/3",
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2},
        created_by_id=get_or_create_system_user_pk(),
    )
    heavy_snapshot = Snapshot.objects.create(crawl=heavy_crawl, url=heavy_crawl.urls)
    source = heavy_snapshot.output_dir / "staticfile" / "links.txt"
    source.parent.mkdir(parents=True)
    source.write_text("https://example.com/saved/3\n")
    snapshot_ids.append(str(heavy_snapshot.id))
    runner = CrawlRunner(heavy_crawl, selected_plugins=["parse_txt_urls"], show_progress=False)
    runner.bus.on(SnapshotEvent, observe)
    runner.bus.on(SnapshotCompletedEvent, release)
    capture_started_ns = time.time_ns()
    caplog.clear()
    try:
        with caplog.at_level("INFO", logger="archivebox.workers.runner"):
            asyncio.run(runner.run())
    finally:
        for child in children.values():
            assert child.stdin is not None
            child.stdin.close()
            assert child.wait(timeout=10) == 0
    (tmp_path / "memory-observations.json").write_text(json.dumps(measurements, indent=2))
    assert len(measurements) == 4, measurements
    assert measurements[0]["index"] == 0 and measurements[3]["index"] == 3, measurements
    assert {item["index"] for item in measurements[1:3]} == {1, 2}, measurements
    assert measurements[2]["active_allocations"] == 2, measurements
    isolated_cost = measurements[1]["cost"]
    assert isolated_cost > size // 2, measurements
    if heavy_overlap:
        assert measurements[2]["cost"] > measurements[1]["previous_cost"] + size // 2, measurements
    else:
        assert measurements[2]["cost"] == measurements[2]["previous_cost"], measurements
    assert measurements[3]["previous_cost"] == learned_before_heavy, measurements
    # The final crawl contains just one heavier capture; it must still teach
    # admission a larger cost rather than freezing the initial warmup forever.
    assert measurements[3]["active_allocations"] == 1
    assert runner._observed_snapshot_cost > isolated_cost + size, measurements
    assert Snapshot.objects.filter(crawl=heavy_crawl, status="sealed").count() == 1
    assert ArchiveResult.objects.filter(snapshot__crawl=heavy_crawl, plugin="parse_txt_urls", status="succeeded").count() == 1
    records = [message for message in caplog.messages if message.startswith("Snapshot admission:")]
    assert len(records) == 1
    fields = dict(item.split("=", 1) for item in records[0].split() if "=" in item)
    assert fields["cost_source"] == "sampled_peak"
    assert int(fields["previous_cost_bytes"]) == learned_before_heavy
    assert capture_started_ns <= int(fields["sample_finished_unix_ns"]) <= time.time_ns()
    assert fields["sample_tracked_count"] == "1"
    total_bytes = sum(int(fields[f"sample_{field}_bytes"]) for field in ("pss", "swap", "rss_fallback"))
    growth = total_bytes - int(fields["baseline_bytes"])
    assert growth == int(fields["sample_growth_bytes"]) == runner._observed_snapshot_cost

    # A subsequent automatic crawl reuses the real allocation measurement.
    learned = resource_admission.observed_snapshot_cost
    assert learned is not None and learned > size
    next_crawl = Crawl.objects.create(
        urls="https://example.com/next",
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 0},
        created_by_id=get_or_create_system_user_pk(),
    )
    next_snapshot = Snapshot.objects.create(crawl=next_crawl, url=next_crawl.urls)
    source = next_snapshot.output_dir / "staticfile" / "links.txt"
    source.parent.mkdir(parents=True)
    source.write_text("https://example.com/next-saved\n")
    next_runner = CrawlRunner(next_crawl, show_progress=False)
    observed = []
    next_runner.bus.on(SnapshotEvent, lambda event: observed.append(next_runner._observed_snapshot_cost))
    asyncio.run(next_runner.run())
    assert observed == [learned]
    assert ArchiveResult.objects.filter(snapshot=next_snapshot, plugin="parse_txt_urls", status="succeeded").count() == 1
