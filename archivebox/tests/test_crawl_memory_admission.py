"""Measure actual allocations while the runner executes real parser captures."""

import asyncio
import json
import subprocess

import pytest

from abx_dl.events import SnapshotCompletedEvent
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
def test_zero_net_growth_warmup_uses_measured_process_tree_baseline(crawl, caplog):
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
        resource_admission.observed_snapshot_cost = None
        with caplog.at_level("INFO", logger="archivebox.workers.runner"):
            runner._finish_warmup_snapshot(str(snapshot.id))
        records = [message for message in caplog.messages if message.startswith("Snapshot admission:")]
        assert len(records) == 1
        assert f"cost_source=baseline_fallback previous_cost_bytes=None baseline_bytes={baseline}" in records[0]
        assert "sample_finished_unix_ns=None" in records[0]
        assert runner._observed_snapshot_cost == baseline
        assert resource_admission.observed_snapshot_cost == baseline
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
                and isinstance(record.args, tuple)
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
    assert snapshot.status == Snapshot.StatusChoices.QUEUED
    assert snapshot.downloaded_at is None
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
    assert snapshot.downloaded_at > downloaded_at
    assert snapshot.retry_at is None
    assert "RETRY_PLUGINS" not in snapshot.config
    assert preserved.read_text() == "Already archived bytes\n"
    assert (snapshot.output_dir / "hashes/hashes.json").is_file()
    assert ArchiveResult.objects.get(snapshot=snapshot, plugin="hashes").status == ArchiveResult.StatusChoices.SUCCEEDED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("explicit_snapshots", [False, True], ids=["projected", "explicit"])
def test_runner_can_capture_with_a_previous_peak_larger_than_available_memory(explicit_snapshots, fresh_memory_history):
    import gc
    import mmap

    import psutil

    from archivebox.workers.resource_admission import resource_admission

    previous_peak = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    assert previous_peak > resource_admission.memory_headroom()
    resource_admission.observed_snapshot_cost = previous_peak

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

    # Collect earlier captures before the baseline. A bytearray can reuse
    # resident heap pages, so fault in a fresh mapping to ensure the short
    # parser has measurable growth at the runner's completion sample.
    gc.collect()
    buffers = []

    def hold_capture_memory(event: SnapshotCompletedEvent):
        if event.snapshot_id == str(snapshot.pk):
            pages = mmap.mmap(-1, 32 * 1024 * 1024)
            for offset in range(0, len(pages), mmap.PAGESIZE):
                pages[offset] = 1
            buffers.append(pages)

    runner.bus.on(SnapshotCompletedEvent, hold_capture_memory)
    asyncio.run(runner.run())
    snapshot.refresh_from_db()
    assert not runner._resource_deferred
    assert snapshot.status == "sealed"
    assert ArchiveResult.objects.filter(snapshot=snapshot, plugin="parse_txt_urls", status="succeeded").exists()
    assert len(buffers) == 1
    assert previous_peak // 2 < resource_admission.observed_snapshot_cost < previous_peak
