"""Tests for MAX/SIZE crawl limit config behavior."""

import asyncio
from importlib.resources import files
from pathlib import Path

import pytest

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, cli_env, run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.workers.models import RETRY_AT_MAX

pytestmark = pytest.mark.django_db(transaction=True)


def test_create_snapshots_from_urls_respects_max_urls(admin_user):
    crawl = Crawl.objects.create(
        urls="\n".join(
            [
                "https://example.com/root",
                "https://example.com/about",
                "https://example.com/contact",
            ],
        ),
        config={"CRAWL_MAX_URLS": 2},
        created_by=admin_user,
    )

    created = crawl.create_snapshots_from_urls()

    assert [snapshot.url for snapshot in created] == [
        "https://example.com/root",
        "https://example.com/about",
    ]
    assert crawl.snapshot_set.count() == 2
    assert crawl.remaining_snapshot_capacity() == 0
    assert crawl.limit_stop_reason() == "crawl_max_urls"
    assert crawl.add_url({"url": "https://example.com/extra", "depth": 1}) is False


def test_crawl_stop_reason_keeps_specific_limit_reason_over_lifecycle_fallback(admin_user):
    crawl = Crawl.objects.create(
        urls="\n".join(
            [
                "https://example.com/root",
                "https://example.com/about",
            ],
        ),
        config={"CRAWL_MAX_URLS": 1},
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
        created_by=admin_user,
    )
    Snapshot.objects.create(
        url="https://example.com/root",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        timestamp="1700000000.011",
    )

    assert crawl.stop_reason() == "crawl_max_urls"


def test_project_discovered_snapshots_refreshes_crawl_limits(tmp_path):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import run_test_hook
    from archivebox.services.snapshot_service import aproject_discovered_snapshots

    crawl = Crawl.objects.create(
        urls="https://example.com",
        max_depth=0,
        config={"CRAWL_MAX_URLS": 5},
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        depth=0,
    )
    snap_dir = Path(snapshot.output_dir)
    staticfile_dir = snap_dir / "staticfile"
    parser_dir = snap_dir / "parse_txt_urls"
    staticfile_dir.mkdir(parents=True, exist_ok=True)
    parser_dir.mkdir(parents=True, exist_ok=True)
    (staticfile_dir / "input.txt").write_text(
        "https://example.com/child-a\nhttps://example.com/child-b\n",
        encoding="utf-8",
    )
    hook_path = Path(str(files("abx_plugins.plugins.parse_txt_urls").joinpath("on_Snapshot__71_parse_txt_urls.py")))
    process = run_test_hook(
        hook_path,
        parser_dir,
        config={"ABXPKG_LIB_DIR": str(tmp_path / "lib"), "SNAP_DIR": str(snap_dir)},
        timeout=30,
        url=snapshot.url,
        depth=snapshot.depth,
    )
    process.refresh_from_db()
    assert process.exit_code == 0, process.stderr

    Crawl.objects.filter(id=crawl.id).update(max_depth=1)
    # This is the same projector used by result and cleanup consumers. Discovery
    # is settled there, before completion; the runner only admits its DB rows.
    asyncio.run(aproject_discovered_snapshots(str(snapshot.id)))

    child_snapshots = list(crawl.snapshot_set.filter(depth=1).order_by("url").values_list("url", "status"))
    assert child_snapshots == [
        ("https://example.com/child-a", Snapshot.StatusChoices.QUEUED),
        ("https://example.com/child-b", Snapshot.StatusChoices.QUEUED),
    ]


@pytest.mark.parametrize("claimed", [False, True])
def test_run_snapshot_pauses_descendant_when_crawl_max_size_is_reached(tmp_path, claimed):
    from abx_dl.events import CrawlStartEvent, SnapshotEvent
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://example.com",
        config={
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
            "CRAWL_MAX_SIZE": 16,
        },
        created_by_id=get_or_create_system_user_pk(),
    )
    root = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        depth=0,
        status=Snapshot.StatusChoices.SEALED,
    )
    child = Snapshot.objects.create(
        url="https://example.com/child",
        crawl=crawl,
        depth=1,
        parent_snapshot=root,
        status=Snapshot.StatusChoices.QUEUED,
    )
    Snapshot.objects.filter(pk=root.pk).update(output_size=32)

    runner = CrawlRunner(crawl)
    runner.load_run_state()
    if claimed:
        child.start_processing()

    async def run_child_from_crawl_start() -> list[SnapshotEvent]:
        async def on_crawl_start(_event: CrawlStartEvent) -> None:
            await runner.run_snapshot(str(child.id))

        runner.bus.on(CrawlStartEvent, on_crawl_start)
        crawl_start = runner.bus.emit(
            CrawlStartEvent(
                url=root.url,
                snapshot_id=str(root.id),
                output_dir=str(crawl.output_dir),
                event_timeout=30,
                event_handler_timeout=30,
            ),
        )
        await crawl_start.now()
        await crawl_start.event_results_list()
        await runner.bus.wait_until_idle()
        return await runner.bus.filter(SnapshotEvent, child_of=crawl_start, past=True)

    snapshot_events = asyncio.run(run_child_from_crawl_start())

    child.refresh_from_db()
    crawl.refresh_from_db()
    assert (crawl.status, crawl.retry_at) == (Crawl.StatusChoices.PAUSED, RETRY_AT_MAX)
    assert (child.status, child.retry_at) == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX)
    assert child.downloaded_at is None
    assert not child.archiveresult_set.exists()
    assert snapshot_events == []

    crawl.config["CRAWL_MAX_SIZE"] = 64
    crawl.save(update_fields=["config"])
    assert crawl.resume()
    child.refresh_from_db()
    root.refresh_from_db()
    assert crawl.limit_stop_reason() == ""
    assert child.status == Snapshot.StatusChoices.QUEUED
    assert child.retry_at == crawl.retry_at
    assert root.status == Snapshot.StatusChoices.SEALED
    assert crawl.snapshot_set.count() == 2


@pytest.mark.parametrize("limit", ["crawl_max_size", "crawl_timeout"])
def test_seal_snapshot_pauses_queued_descendants_at_limit(limit, admin_client):
    from datetime import timedelta
    from threading import enumerate as threads
    from django.utils import timezone
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.progressmonitor.collection import crawl_summary
    from archivebox.services.snapshot_service import SnapshotService
    from abx_dl.events import SnapshotCleanupEvent, SnapshotCompletedEvent, SnapshotEvent
    from abx_dl.orchestrator import create_bus

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
        config={"CRAWL_MAX_SIZE": 16} if limit == "crawl_max_size" else {"CRAWL_TIMEOUT": 60},
    )
    root = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
    )
    child = Snapshot.objects.create(
        url="https://example.com/child",
        crawl=crawl,
        depth=1,
        parent_snapshot_id=root.id,
        status=Snapshot.StatusChoices.QUEUED,
    )

    lease = timezone.now() + timedelta(minutes=3)
    running = Snapshot.objects.create(url="https://example.com/running", crawl=crawl, status=Snapshot.StatusChoices.STARTED, retry_at=lease)
    Snapshot.objects.filter(pk=root.pk).update(output_size=32, created_at=timezone.now() - timedelta(minutes=2))
    assert crawl.limit_stop_reason() == limit

    root_output_dir = str(root.output_dir)
    bus = create_bus(name=f"test_snapshot_limit_cancel_{str(crawl.id).replace('-', '_')}")
    service = SnapshotService(bus, crawl_id=str(crawl.id))
    bus.on(SnapshotCleanupEvent, service.on_SnapshotCleanupEvent)
    try:

        async def emit_event() -> None:
            snapshot_event = bus.emit(
                SnapshotEvent(
                    url=root.url,
                    snapshot_id=str(root.id),
                    output_dir=root_output_dir,
                ),
            )
            await snapshot_event.now()
            # Final file/discovery projection belongs to cleanup, before the
            # short terminal DB projection. Exercise both actual consumers.
            cleanup = SnapshotCleanupEvent(url=root.url, snapshot_id=str(root.id), output_dir=root_output_dir)
            cleanup.event_parent_id = snapshot_event.event_id
            await bus.emit(cleanup).now()
            await cleanup.event_results_list()
            completed_event = SnapshotCompletedEvent(
                url=root.url,
                snapshot_id=str(root.id),
                output_dir=root_output_dir,
            )
            completed_event.event_parent_id = snapshot_event.event_id
            await bus.emit(completed_event).now()

        asyncio.run(emit_event())
    finally:
        asyncio.run(bus.wait_until_idle())
        asyncio.run(bus.destroy())

    root.refresh_from_db()
    child.refresh_from_db()
    assert root.status == Snapshot.StatusChoices.SEALED
    running.refresh_from_db()
    assert (running.status, running.retry_at) == (Snapshot.StatusChoices.STARTED, lease)
    crawl.refresh_from_db()
    assert (crawl.status, crawl.retry_at) == (Crawl.StatusChoices.PAUSED, RETRY_AT_MAX)
    assert (child.status, child.retry_at) == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX)
    assert child.downloaded_at is None
    assert not child.archiveresult_set.exists()

    # Live Progress samples the sealed output and first snapshot in the background.
    crawl_summary(crawl.pk, completed=1)
    for thread in threads():
        if thread.name == "crawl-summary":
            thread.join(timeout=10)

    def progress_reason():
        data = admin_client.get("/progress.json", HTTP_HOST=ADMIN_TEST_HOST).json()
        return next(row["limit_stop_reason"] for row in data["active_crawls"] if row["id"] == str(crawl.pk))

    assert progress_reason() == limit
    assert crawl.resume()
    assert crawl.pause()
    assert progress_reason() == ""


def test_recursive_crawl_respects_max_urls(tmp_path, initialized_archive, recursive_test_site):
    """Test that recursive discovery stops creating snapshots at max_urls."""
    env = cli_env(disable_extractors=True)

    env = env.copy()
    env.update(
        {
            "URL_ALLOWLIST": r"127\.0\.0\.1[:/].*",
            "SAVE_WGET": "true",
            "USE_CHROME": "false",
            "USE_COLOR": "false",
            "SHOW_PROGRESS": "false",
        },
    )

    result = run_archivebox_cmd(
        [
            "add",
            "--depth=2",
            "--max-urls=4",
            "--plugins=wget,parse_html_urls",
            recursive_test_site["root_url"],
        ],
        env=env,
        timeout=120,
    )
    stdout, stderr = result.stdout, result.stderr

    if stderr:
        print(f"\n=== STDERR ===\n{stderr}\n=== END STDERR ===\n")
    if stdout:
        print(f"\n=== STDOUT (last 2000 chars) ===\n{stdout[-2000:]}\n=== END STDOUT ===\n")

    assert result.returncode == 0, result.stderr

    with use_archivebox_db(tmp_path):
        crawl_obj = Crawl.objects.order_by("-created_at").first()
        crawl = (crawl_obj.max_depth, crawl_obj.config["CRAWL_MAX_URLS"]) if crawl_obj else None
        snapshot_rows = list(Snapshot.objects.order_by("depth", "url").values_list("url", "depth", "parent_snapshot_id"))
        depth_counts = {
            depth: Snapshot.objects.filter(depth=depth).count() for depth in set(Snapshot.objects.values_list("depth", flat=True))
        }

    assert crawl == (2, 4)
    assert len(snapshot_rows) == 4
    assert depth_counts.get(0, 0) == 1
    assert depth_counts.get(1, 0) == 3
    assert depth_counts.get(2, 0) == 0
    assert depth_counts.get(3, 0) == 0
    assert set(recursive_test_site["child_urls"]).issubset({url for url, depth, _parent in snapshot_rows if depth == 1})


def test_crawl_limits_use_database_and_allow_increased_budgets(admin_user):
    from datetime import timedelta
    from django.utils import timezone

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by=admin_user,
        config={"CRAWL_MAX_URLS": 1, "CRAWL_MAX_SIZE": 16, "CRAWL_TIMEOUT": 1},
    )
    snapshot = crawl.create_snapshots_from_urls()[0]
    Snapshot.objects.filter(pk=snapshot.pk).update(output_size=32)
    assert crawl.limit_stop_reason() == "crawl_max_size"
    assert crawl.mark_started()
    first_snapshot_time = timezone.now() - timedelta(seconds=2)
    Snapshot.objects.filter(pk=snapshot.pk).update(created_at=first_snapshot_time)
    assert crawl.limit_stop_reason() == "crawl_timeout"
    crawl.config = {"CRAWL_MAX_URLS": 1, "CRAWL_MAX_SIZE": 64, "CRAWL_TIMEOUT": 60}
    crawl.save(update_fields=["config"])
    assert crawl.limit_stop_reason() == "crawl_max_urls"
    crawl.config["CRAWL_MAX_URLS"] = 2
    crawl.save(update_fields=["config"])
    assert crawl.limit_stop_reason() == ""
    assert crawl.add_url({"url": "https://example.com/next", "depth": 0})
    assert len(crawl.create_snapshots_from_urls()) == 1
    assert crawl.snapshot_set.count() == 2
    assert crawl.limit_stop_reason() == "crawl_max_urls"
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.QUEUED)
    crawl.refresh_from_db()
    assert crawl.mark_started()
    snapshot.refresh_from_db()
    assert snapshot.created_at == first_snapshot_time
    assert not (Path(crawl.output_dir) / ".abx-dl").exists()


def test_crawl_timeout_starts_with_first_snapshot_not_crawl_creation(admin_user):
    from datetime import timedelta
    from django.utils import timezone

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by=admin_user,
        created_at=timezone.now() - timedelta(days=1),
        config={"CRAWL_TIMEOUT": 60},
    )
    assert crawl.limit_stop_reason() == ""
    first = crawl.create_snapshots_from_urls()[0]
    assert crawl.limit_stop_reason() == ""
    Snapshot.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(seconds=61))
    Snapshot.objects.create(crawl=crawl, url="https://example.com/next")
    assert crawl.limit_stop_reason() == "crawl_timeout"
    assert not first.archiveresult_set.exists()


def test_resume_after_size_limit_keeps_discovered_urls_and_skips_completed_root(initialized_archive, recursive_test_site):
    env = cli_env(PLUGINS="wget,parse_html_urls", CRAWL_MAX_CONCURRENT_SNAPSHOTS="1", URL_ALLOWLIST=r"127\.0\.0\.1[:/].*")
    result = run_archivebox_cmd(
        ["add", "--depth=1", "--crawl-max-size=1", "--plugins=wget,parse_html_urls", recursive_test_site["root_url"]],
        cwd=initialized_archive,
        env=env,
        check=True,
    )
    assert isinstance(result.stdout, str) and "total urls snapshotted: 1" in result.stdout
    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.get()
        root = crawl.snapshot_set.get(depth=0)
        assert root.status == Snapshot.StatusChoices.SEALED
        assert root.downloaded_at
        assert crawl.is_paused
        children = {child.url: child.pk for child in crawl.snapshot_set.filter(depth=1, status=Snapshot.StatusChoices.PAUSED)}
        assert set(children) == set(recursive_test_site["child_urls"])
        crawl.config["CRAWL_MAX_SIZE"] = 10000000
        crawl.save(update_fields=["config"])
        assert crawl.resume()

    run_archivebox_cmd(["run", f"--crawl-id={crawl.pk}"], cwd=initialized_archive, env=env, check=True)
    with use_archivebox_db(initialized_archive):
        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.SEALED
        assert Snapshot.objects.get(pk=root.pk).downloaded_at == root.downloaded_at
        assert crawl.snapshot_set.count() == len(children) + 1
        for child in crawl.snapshot_set.filter(depth=1):
            assert child.pk == children[child.url]
            assert child.status == Snapshot.StatusChoices.SEALED
            assert child.archiveresult_set.filter(plugin="wget", status="succeeded").exists()
