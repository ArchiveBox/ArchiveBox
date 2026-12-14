"""Measure actual allocations while the runner executes real parser captures."""

import asyncio
import json
import subprocess
import time

import pytest

from abx_dl.events import SnapshotCompletedEvent, SnapshotEvent
from archivebox.base_models.models import get_or_create_system_user_pk
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.workers.runner import CrawlRunner


@pytest.fixture
def fresh_memory_history():
    from archivebox.workers.resource_admission import resource_admission

    previous = resource_admission.observed_snapshot_cost
    resource_admission.observed_snapshot_cost = None
    try:
        yield
    finally:
        resource_admission.observed_snapshot_cost = previous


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
    allocation_pids = {}
    measurements = []
    size = 96 * 1024 * 1024
    overlap_started = asyncio.Event()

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
                "import os, sys; data=bytearray(int(sys.argv[1])); print(os.getpid(), len(data), flush=True); sys.stdin.read()",
                str(allocation_size),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        children[event.snapshot_id] = child
        assert child.stdout is not None
        allocation_pid, allocated = map(int, child.stdout.readline().split())
        assert allocated == allocation_size
        allocation_pids[index] = allocation_pid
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
            await overlap_started.wait()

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
    assert fields["candidate_cost_source"] == "sampled_peak"
    assert int(fields["candidate_cost_bytes"]) == runner._observed_snapshot_cost
    assert int(fields["previous_cost_bytes"]) == learned_before_heavy
    assert capture_started_ns <= int(fields["sample_finished_unix_ns"]) <= time.time_ns()
    assert fields["sample_tracked_count"] == "1"
    total_bytes = sum(int(fields[f"sample_{field}_bytes"]) for field in ("pss", "swap", "rss_fallback"))
    growth = total_bytes - int(fields["baseline_bytes"])
    assert growth == int(fields["sample_growth_bytes"]) == runner._observed_snapshot_cost
    largest = dict(tuple(map(int, entry.split(":"))) for entry in fields["sample_largest_processes"].split(","))
    assert 1 <= len(largest) <= 8
    assert largest[allocation_pids[3]] >= size * 4
    assert sum(largest.values()) <= total_bytes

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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("keep_prior", [False, True], ids=["baseline-wins", "prior-decay-wins"])
def test_zero_net_growth_warmup_uses_measured_process_tree_baseline(crawl, caplog, keep_prior):
    from archivebox.workers.resource_admission import resource_admission

    snapshot = Snapshot.objects.create(crawl=crawl, url="https://example.com/measured-warmup")
    runner = CrawlRunner(crawl, show_progress=False)
    previous_cost = resource_admission.observed_snapshot_cost
    before = resource_admission.process_tree_memory()
    assert before is not None
    child = subprocess.Popen(
        [
            "uv",
            "run",
            "python",
            "-c",
            "import sys; data=bytearray(64 * 1024 * 1024); print(len(data), flush=True); sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == str(64 * 1024 * 1024)
        baseline = resource_admission.process_tree_memory()
        assert baseline is not None and baseline > before + 32 * 1024 * 1024
        assert child.stdin is not None
        child.stdin.close()
        assert child.wait(timeout=10) == 0
        after = resource_admission.process_tree_memory()
        assert after is not None and after < baseline

        # Exercise finish with a real isolated baseline and zero sampled peak;
        # the separate real CLI test covers the full capture lifecycle.
        runner._memory_baseline = baseline
        runner._memory_peak_cost = 0
        runner._observed_snapshot_cost = None
        runner.max_concurrent_snapshots = 3
        prior = baseline * 2 if keep_prior else None
        resource_admission.observed_snapshot_cost = prior
        with caplog.at_level("INFO", logger="archivebox.workers.runner"):
            runner._finish_warmup_snapshot(str(snapshot.id))
        records = [message for message in caplog.messages if message.startswith("Snapshot admission:")]
        assert len(records) == 1
        fields = dict(item.split("=", 1) for item in records[0].split() if "=" in item)
        assert fields["cost_source"] == ("prior_decay" if keep_prior else "baseline_fallback")
        assert fields["previous_cost_bytes"] == str(prior)
        assert int(fields["baseline_bytes"]) == baseline
        assert int(fields["candidate_cost_bytes"]) == baseline
        assert fields["candidate_cost_source"] == "baseline_fallback"
        assert fields["sample_finished_unix_ns"] == "None"
        retained = int(prior * 0.9) if prior is not None else baseline
        assert runner._observed_snapshot_cost == retained
        assert resource_admission.observed_snapshot_cost == retained
        assert resource_admission.slots_for_headroom(3, active=0, observed_cost=baseline, available=baseline) == 1
        assert resource_admission.slots_for_headroom(3, active=0, observed_cost=baseline, available=baseline * 2) == 2
    finally:
        if child.poll() is None:
            assert child.stdin is not None
            child.stdin.close()
            assert child.wait(timeout=10) == 0
        resource_admission.observed_snapshot_cost = previous_cost
        asyncio.run(runner.bus.destroy(clear=False))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("explicit_snapshots", [False, True], ids=["projected", "explicit"])
@pytest.mark.parametrize("requirement", ["capture", "reserve"])
def test_memory_deferral_keeps_durable_work_and_recovers(explicit_snapshots, requirement):
    import psutil
    from django.utils import timezone
    from archivebox.workers.runner import defer_crawl_for_resources
    from archivebox.workers.resource_admission import resource_admission

    crawl = Crawl.objects.create(
        urls="https://archivebox.io/tests/memory-admission",
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 1},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    source = snapshot.output_dir / "staticfile" / "links.txt"
    source.parent.mkdir(parents=True)
    source.write_text("https://archivebox.io/tests/retained-memory-output\n")
    before = timezone.now()
    impossible_cost = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    if requirement == "reserve":
        # Set the real hook guard's reserve above this host's capacity without
        # allocating RAM. Admission must defer before a hook can be killed for
        # entering that same reserve, including the first unmeasured capture.
        crawl.config["MEMORY_MIN_FREE"] = impossible_cost
        crawl.save(update_fields=["config"])
    assert defer_crawl_for_resources(crawl, required_memory=impossible_cost if requirement == "capture" else 0)
    snapshot.refresh_from_db()
    crawl.refresh_from_db()
    assert snapshot.status == "queued" and snapshot.downloaded_at is None
    assert snapshot.retry_at > before and crawl.retry_at > before
    assert not ArchiveResult.objects.filter(snapshot=snapshot).exists()
    assert source.read_text() == "https://archivebox.io/tests/retained-memory-output\n"

    if requirement == "reserve":
        crawl.config["MEMORY_MIN_FREE"] = 0
        crawl.save(update_fields=["config"])

    # The memory requirement fits again, but real host CPU/IO pressure can
    # still defer admission. Let the foreground runner exercise its normal
    # pressure wait instead of assuming the CI host is idle at this instant.
    assert resource_admission.memory_headroom() > 0
    runner = CrawlRunner(
        crawl,
        snapshot_ids=[str(snapshot.id)] if explicit_snapshots else None,
        selected_plugins=["parse_txt_urls"],
        show_progress=False,
    )

    async def run_when_due():
        # The collection scheduler respects the real retry_at written above.
        await asyncio.sleep(max(0, (snapshot.retry_at - timezone.now()).total_seconds()))
        await runner.run()

    asyncio.run(run_when_due())
    assert not runner._resource_deferred
    snapshot.refresh_from_db()
    assert snapshot.status == "sealed" and snapshot.downloaded_at is not None
    assert Snapshot.objects.filter(crawl=crawl).count() == 1
    assert ArchiveResult.objects.filter(snapshot=snapshot, plugin="parse_txt_urls", status="succeeded").count() == 1
    output = snapshot.output_dir / "parse_txt_urls" / "urls.jsonl"
    records = [json.loads(line) for line in output.read_text().splitlines()]
    assert any(record["url"] == "https://archivebox.io/tests/retained-memory-output" for record in records)


@pytest.mark.django_db(transaction=True)
def test_foreground_crawl_finishes_after_transient_memory_pressure(fresh_memory_history):
    import logging

    import psutil

    urls = ("https://archivebox.io/", "https://docs.archivebox.io/")
    crawl = Crawl.objects.create(
        urls="\n".join(urls),
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 1},
        created_by_id=get_or_create_system_user_pk(),
    )
    first, second = (Snapshot.objects.create(crawl=crawl, url=url) for url in urls)
    for snapshot, link in zip((first, second), reversed(urls), strict=True):
        source = snapshot.output_dir / "staticfile" / "links.txt"
        source.parent.mkdir(parents=True)
        source.write_text(f"{link}\n")

    runner = CrawlRunner(crawl, show_progress=False, config_overrides={"MEMORY_MIN_FREE": 0})
    reserve = psutil.virtual_memory().total + psutil.swap_memory().total + 1

    def set_reserve(event: SnapshotCompletedEvent):
        if event.snapshot_id == str(first.id):
            runner.config_overrides["MEMORY_MIN_FREE"] = reserve

    class RestoreReserve(logging.Handler):
        restored = False

        def emit(self, record):
            if (
                record.msg == "Capture admission deferred for crawl %s: %s"
                and str(record.args[0]) == str(crawl.id)
                and runner.config_overrides["MEMORY_MIN_FREE"] == reserve
            ):
                runner.config_overrides["MEMORY_MIN_FREE"] = 0
                self.restored = True

    # Restore actual capacity at the deferral boundary, before the next check,
    # rather than relying on CPU load to change at the right instant.
    runner.bus.on(SnapshotCompletedEvent, set_reserve)
    logger = logging.getLogger("archivebox.workers.runner")
    handler = RestoreReserve()
    logger.addHandler(handler)
    try:
        asyncio.run(runner.run())
    finally:
        logger.removeHandler(handler)

    assert handler.restored
    assert set(
        ArchiveResult.objects.filter(snapshot__crawl=crawl, plugin="parse_txt_urls", status="succeeded").values_list(
            "snapshot_id",
            flat=True,
        ),
    ) == {
        first.id,
        second.id,
    }


@pytest.mark.django_db(transaction=True)
def test_sealed_plugin_request_survives_resource_deferral(cached_abxpkg_lib_dir):
    import psutil
    from django.utils import timezone

    crawl = Crawl.objects.create(
        urls="https://archivebox.io/tests/sealed-memory-admission",
        config={"PLUGINS": "hashes", "MEMORY_MIN_FREE": psutil.virtual_memory().total + psutil.swap_memory().total + 1},
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
    )
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url=crawl.urls,
        status=Snapshot.StatusChoices.SEALED,
        downloaded_at=timezone.now(),
        retry_at=None,
    )
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    preserved = snapshot.output_dir / "preserved.txt"
    preserved.write_text("Already archived bytes\n")
    downloaded_at = snapshot.downloaded_at
    snapshot.schedule_plugin_run(["hashes"])
    before = timezone.now()
    runner = CrawlRunner(crawl, show_progress=False, wait_for_resources=False)
    asyncio.run(runner.run())
    snapshot.refresh_from_db()
    crawl.refresh_from_db()
    assert runner._resource_deferred
    assert snapshot.retry_at > before and crawl.retry_at > before
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert snapshot.downloaded_at == downloaded_at
    assert snapshot.config["RETRY_PLUGINS"] == ["hashes"]
    assert not ArchiveResult.objects.filter(snapshot=snapshot).exists()

    crawl.config["MEMORY_MIN_FREE"] = 0
    crawl.save(update_fields=["config"])
    runner = CrawlRunner(crawl, show_progress=False)

    async def run_when_due():
        await asyncio.sleep(max(0, (snapshot.retry_at - timezone.now()).total_seconds()))
        await runner.run()

    asyncio.run(run_when_due())
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert snapshot.downloaded_at == downloaded_at
    assert snapshot.retry_at is None
    assert "RETRY_PLUGINS" not in snapshot.config
    assert preserved.read_text() == "Already archived bytes\n"
    assert (snapshot.output_dir / "hashes/hashes.json").is_file()
    assert ArchiveResult.objects.get(snapshot=snapshot, plugin="hashes").status == ArchiveResult.StatusChoices.SUCCEEDED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("explicit_snapshots", [False, True], ids=["projected", "explicit"])
def test_runner_can_capture_with_a_previous_peak_larger_than_available_memory(monkeypatch, explicit_snapshots, fresh_memory_history):
    from archivebox.workers.resource_admission import resource_admission

    # Keep both caller paths and the real parser; control only the resource
    # sample so the previous capture peaks higher than this one can need.
    monkeypatch.setattr(resource_admission, "memory_headroom", lambda **kwargs: 3 * 1024**3)
    monkeypatch.setattr(resource_admission, "_checked_at", float("inf"))
    monkeypatch.setattr(resource_admission, "_reason", None)
    resource_admission.observed_snapshot_cost = 4_576_567_296

    crawl = Crawl.objects.create(
        urls="https://archivebox.io/",
        config={"PLUGINS": "parse_txt_urls", "CRAWL_MAX_CONCURRENT_SNAPSHOTS": 3},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    source = snapshot.output_dir / "staticfile" / "links.txt"
    source.parent.mkdir(parents=True)
    source.write_text("https://docs.archivebox.io/\n")
    runner = CrawlRunner(
        crawl,
        snapshot_ids=[str(snapshot.id)] if explicit_snapshots else None,
        selected_plugins=["parse_txt_urls"],
        show_progress=False,
        wait_for_resources=False,
    )

    asyncio.run(runner.run())
    snapshot.refresh_from_db()
    assert not runner._resource_deferred
    assert snapshot.status == "sealed"
    assert ArchiveResult.objects.filter(snapshot=snapshot, plugin="parse_txt_urls", status="succeeded").exists()
    assert resource_admission.observed_snapshot_cost < 4_576_567_296
