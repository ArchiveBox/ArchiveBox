#!/usr/bin/env python3
# ci-runner: hosted
# This measures memory before admitting parallel captures. The shared host
# can hit the reserve and stop Chrome before the first measurement finishes.
"""Integration tests for recursive crawling functionality."""

import asyncio
import os
import time
import re
from datetime import datetime, timezone

import pytest

from abx_dl.events import SnapshotEvent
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
    io_scope = r"io_psi_scope=(?:nearest_cgroup|ancestor_cgroup|host)"
    io_interval = r"(?: io_full_delta_us=\d+ io_full_interval_us=\d+)?"
    pressure_times = [
        datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        for source, suffix in (
            ("runner", ""),
            ("resource_admission", r" \(active=\d+ slots=0 adaptive=\d+\)"),
        )
        for stamp in re.findall(
            rf"\[([^]\n]+)\] WARNING archivebox.workers.{source} Capture admission deferred for crawl {re.escape(crawl_id)}: "
            rf"{pressure_reason}(?:, {pressure_reason})*(?:; {io_scope} io_full_avg10=\d+\.\d+{io_interval})?{suffix}$",
            stderr,
            re.M,
        )
    ]
    # A slot check can find an empty queue, even twice in the same second
    # as the last launch. Use the runner's interleaved hook starts to keep
    # only the last check before each launch and discard trailing polls.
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
        for before_hook in re.split(r"^\[STARTED\] Snapshot ", stderr, flags=re.M)[:-1]
        for stamp, adaptive, active, slots, cost, available, parallel, io_avg in re.findall(
            r"\[([^]\n]+)\] INFO archivebox.workers.resource_admission Snapshot admission decision: "
            r"configured=3 adaptive=(\d+) active=(\d+) slots=(\d+) observed_cost=(\d+) available=(\d+) "
            r"active_memory=(?:None|\d+) parallel_available=(None|\d+) pressure=(?:none|"
            rf"io stalls {io_scope} io_full_avg10=(\d+\.\d+){io_interval})$",
            before_hook,
            re.M,
        )[-1:]
        # A refill poll can run in the same second as a new capture.
        # A zero-slot decision cannot have launched any of its hooks.
        if int(slots) > 0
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
    """urls-one-by-one measures the first capture before admitting the next two."""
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
            "CRAWL_ALGORITHM": "urls-one-by-one",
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
        (runner_log,) = (initialized_archive / "logs").glob("worker_runner_add_*.log")
        assert_explained_serial_admission(runner_log.read_text(), str(crawl.id), starts)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("heavy_overlap", [False, True])
def test_parallel_capture_growth_is_not_reused_as_one_snapshot_cost(heavy_overlap, fresh_memory_history, caplog):
    from contextlib import AsyncExitStack, asynccontextmanager

    from archivebox.workers.resource_admission import resource_admission

    crawl = Crawl.objects.create(
        urls="https://example.com/admission",
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshots = [Snapshot.objects.create(crawl=crawl, url=f"https://example.com/admission/{index}") for index in range(4)]
    size = 96 * 1024 * 1024
    measurements = []

    @asynccontextmanager
    async def allocation(runner, index, allocation_size):
        snapshot_id = str(snapshots[index].id)
        child = await asyncio.create_subprocess_exec(
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            "import sys; data=bytearray(int(sys.argv[1])); print(len(data), flush=True); sys.stdin.read()",
            str(allocation_size),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        task = asyncio.create_task(child.wait())
        runner.snapshot_tasks[snapshot_id] = task
        try:
            assert child.stdout is not None
            assert (await asyncio.wait_for(child.stdout.readline(), timeout=10)).strip() == str(allocation_size).encode()
            assert not task.done()
            yield
        finally:
            runner.snapshot_tasks.pop(snapshot_id)
            if child.stdin is not None:
                child.stdin.close()
            assert await asyncio.wait_for(task, timeout=10) == 0

    async def measure_batch(runner, allocations):
        # Exercise the real observer on owned child lifetimes, independent of
        # whether this host's I/O policy currently admits parallel captures.
        runner._observed_snapshot_cost = resource_admission.observed_snapshot_cost
        runner._memory_baseline = resource_admission.process_tree_memory()
        runner._memory_peak_cost = 0
        runner._memory_peak_sample = None
        assert runner._memory_baseline
        async with AsyncExitStack() as children:
            for index, allocation_size in allocations:
                await children.enter_async_context(allocation(runner, index, allocation_size))
                prior = runner._observed_snapshot_cost
                assert all(not task.done() for task in runner.snapshot_tasks.values())
                growth = await runner._observe_snapshot_memory()
                assert growth is not None
                measurements.append(
                    {
                        "index": index,
                        "active_allocations": len(runner.snapshot_tasks),
                        "growth": growth,
                        "previous_cost": prior,
                        "cost": runner._observed_snapshot_cost,
                    },
                )
        runner._finish_warmup_snapshot(str(snapshots[allocations[-1][0]].id))

    runner = CrawlRunner(crawl, show_progress=False)
    asyncio.run(measure_batch(runner, [(0, size)]))
    # Ensure that the lighter overlap really does lower the average even
    # when one interpreter faults in more pages than another.
    asyncio.run(measure_batch(runner, [(1, size), (2, 3 * size if heavy_overlap else size // 2)]))
    learned_before_heavy = resource_admission.observed_snapshot_cost
    capture_started_ns = time.time_ns()
    caplog.clear()
    with caplog.at_level("INFO", logger="archivebox.workers.runner"):
        asyncio.run(measure_batch(runner, [(3, 5 * size)]))

    assert [sample["index"] for sample in measurements] == [0, 1, 2, 3]
    assert [sample["active_allocations"] for sample in measurements] == [1, 1, 2, 1]
    isolated_cost = measurements[1]["cost"]
    assert isolated_cost > size // 2, measurements
    # Verify the exact cost from both children, including interpreter overhead.
    overlap = measurements[2]
    assert overlap["cost"] == max(overlap["previous_cost"], overlap["growth"] // 2), measurements
    assert overlap["cost"] < overlap["growth"], measurements
    if heavy_overlap:
        assert overlap["cost"] > measurements[1]["previous_cost"] + size // 2, measurements
    else:
        assert measurements[2]["cost"] == measurements[2]["previous_cost"], measurements
    assert measurements[3]["previous_cost"] == learned_before_heavy, measurements
    assert runner._observed_snapshot_cost > isolated_cost + size, measurements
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


@pytest.mark.parametrize("algorithm", ["urls-one-by-one", "urls-all-at-once"])
def test_parser_queues_links_once_with_or_without_streaming(algorithm):
    import json

    from abx_dl.events import ProcessStdoutEvent

    crawl = Crawl.objects.create(
        urls="https://archivebox.io/",
        max_depth=1,
        config={"PLUGINS": "parse_txt_urls", "CRAWL_ALGORITHM": algorithm},
        created_by_id=get_or_create_system_user_pk(),
    )
    root = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    links = {"https://github.com/ArchiveBox/ArchiveBox", "https://docs.archivebox.io/"}
    source = root.output_dir / "staticfile" / "links.txt"
    source.parent.mkdir(parents=True)
    source.write_text("\n".join(sorted(links)))
    runner = CrawlRunner(crawl, snapshot_ids=[str(root.id)], show_progress=False, process_discovered_snapshots_inline=False)
    streamed = []
    runner.bus.on(ProcessStdoutEvent, lambda event: streamed.append(event.line))
    asyncio.run(runner.run())

    result = root.archiveresult_set.get(plugin="parse_txt_urls")
    assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
    log = [json.loads(line) for line in result.process.stdout.splitlines() if line.startswith("{")]
    assert {record["url"] for record in log if record["type"] == "Snapshot"} == links
    children = Snapshot.objects.filter(crawl=crawl, parent_snapshot=root, depth=1).values_list("url", flat=True)
    assert sorted(children) == sorted(links)
    # Both modes save the full output. Only urls-all-at-once also projects
    # each link as it arrives, before the final manifest is consumed.
    events = [json.loads(line) for line in streamed if line.startswith("{")]
    if algorithm == "urls-one-by-one":
        assert [event["type"] for event in events] == ["ArchiveResult"]
    else:
        assert [event["type"] for event in events] == ["Snapshot", "Snapshot", "ArchiveResult"]
        assert {event["url"] for event in events[:-1]} == links
