"""Crawl display totals must aggregate without hydrating capture history."""

from archivebox.tests import require
from datetime import timedelta
from threading import enumerate as threads

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.backends.signals import connection_created
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.progressmonitor.collection import capture_times, crawl_summary


@pytest.mark.django_db(transaction=True)
def test_failed_load_count_ignores_plugin_misses_and_cancelled_snapshots(crawl):
    now = timezone.now()
    for index, (status, downloaded, outcomes) in enumerate(
        [
            ("sealed", now, ["failed", "noresults", "succeeded"]),
            ("sealed", now, ["failed", "noresults", "skipped", "succeeded"]),
            ("sealed", now, ["failed", "failed", "succeeded"]),
            ("sealed", now, ["succeeded", "failed", "noresults"]),
            ("sealed", None, ["failed"]),
            ("started", None, ["noresults"]),
            ("sealed", now, ["failed", "succeeded", "succeeded"]),
            ("sealed", now, ["failed", "failed", "failed"]),
            ("sealed", now, ["succeeded", "noresults", "noresults"]),
        ],
    ):
        snapshot = Snapshot.objects.create(
            url=f"https://www.postgresql.org/docs/{index}/",
            timestamp=str(1900510000 + index),
            crawl=crawl,
            status=status,
            downloaded_at=downloaded,
        )
        # A failed navigation counts once even if other hooks saved outputs.
        # Missing optional outputs and failures of other Chrome hooks do not.
        plugins = ["chrome", "chrome" if index in (2, 3) else "dom", "screenshot", "pdf"]
        for i, outcome in enumerate(outcomes):
            hook = "on_Snapshot__30_chrome_navigate" if index >= 4 and i == 0 else f"on_Snapshot__{i}_{plugins[i]}"
            ArchiveResult.objects.create(snapshot=snapshot, plugin=plugins[i], hook_name=hook, status=outcome)
    cache.clear()
    assert crawl_summary(crawl.pk) is None
    for thread in threads():
        if thread.name == "crawl-summary":
            thread.join(timeout=10)
    summary = require(crawl_summary(crawl.pk))
    assert summary["failed"] == 2
    assert summary["avg_snapshot_time"] is None
    assert summary["active_time"] is None
    cache.clear()


@pytest.mark.django_db
def test_active_time_excludes_waiting_and_interrupted_hooks(snapshot):
    now = timezone.now()
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        start_ts=now - timedelta(seconds=30),
        end_ts=now - timedelta(seconds=18),
    )
    # A runner interruption can leave an open result without a running process.
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        hook_name="on_Snapshot__54_title",
        status=ArchiveResult.StatusChoices.STARTED,
        start_ts=now - timedelta(seconds=17),
    )
    expected = {"active_time": 12, "avg_snapshot_time": None}
    assert capture_times(snapshot.crawl_id, None, now) == expected
    assert snapshot.pause()
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.PAUSED
    assert capture_times(snapshot.crawl_id, None, now + timedelta(days=1)) == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("scope", ["crawl", "snapshot", "timed", "empty"])
def test_crawl_summary_aggregates_sealed_rows_once(crawl, scope):
    cache.clear()
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://example.com/crawl-summary/{index}",
                timestamp=str(1900500000 + index),
                status="sealed" if index < 201 else "queued",
                output_size=index,
                downloaded_at=timezone.now() if index % 3 else None,
            )
            for index in range(202)
        ],
    )
    snapshot_id = {"crawl": None, "snapshot": snapshots[12].pk, "timed": snapshots[13].pk, "empty": snapshots[-1].pk}[scope]
    # Three overlapping hooks, a pause and a final hook take 12 active seconds.
    # The cancelled and queued snapshots also have results but cannot count.
    now = timezone.now()
    for index, intervals in [
        (13, [(90, 83), (88, 87), (85, 80), (4, 2)]),
        (14, [(8, 2), (-1, -31)]),  # overlaps the first URL, then post-capture indexing
        (12, [(120, 1)]),
        (201, [(120, 1)]),
    ]:
        for hook, (start, end) in enumerate(intervals):
            ArchiveResult.objects.create(
                snapshot=snapshots[index],
                plugin="chrome",
                hook_name=f"on_Snapshot__{hook}_chrome",
                status="succeeded",
                start_ts=now - timedelta(seconds=start),
                end_ts=now - timedelta(seconds=end),
            )
    background_queries = []

    def record_query(execute, sql, params, many, context):
        background_queries.append(sql)
        return execute(sql, params, many, context)

    def record_connection(sender, connection, **kwargs):
        connection.execute_wrappers.append(record_query)

    connection_created.connect(record_connection)
    try:
        with CaptureQueriesContext(connection) as request_queries:
            assert crawl_summary(crawl.pk, snapshot_id=snapshot_id) is None
        for thread in threads():
            if thread.name == "crawl-summary":
                thread.join(timeout=10)
                assert not thread.is_alive()
    finally:
        connection_created.disconnect(record_connection)
    assert len(request_queries) == 0
    reads = [sql for sql in background_queries if 'FROM "core_snapshot"' in sql]
    assert len(reads) == 1, reads
    assert "COUNT(" in reads[0].upper() and "SUM(" in reads[0].upper(), reads
    summary = crawl_summary(crawl.pk, snapshot_id=snapshot_id)
    expected = {"crawl": (201, 67, 20100), "snapshot": (1, 1, 12), "timed": (1, 0, 13), "empty": (0, 0, 0)}[scope]
    assert summary is not None
    assert tuple(summary[key] for key in ("snapshots", "cancelled", "bytes")) == expected
    assert summary["avg_snapshot_time"] == {"crawl": 9, "timed": 12}.get(scope)
    # Six seconds on the second URL include two seconds already counted on the first.
    assert summary["active_time"] == {"crawl": 16, "timed": 12}.get(scope)
    assert summary["sampled_at"] > 0
    Snapshot.objects.filter(pk=snapshots[12].pk).update(output_size=99999)
    with CaptureQueriesContext(connection) as cached_queries:
        assert crawl_summary(crawl.pk, snapshot_id=snapshot_id) == summary
    assert len(cached_queries) == 0
    cache.clear()


def test_preview_priority_and_recent_images_are_independent_per_tab():
    from archivebox.progressmonitor.views import Previews

    started = timezone.now()
    recent = started + timedelta(seconds=2)
    previews = Previews(["stream", "frames"])
    previews.record("es", "stream", started, "local", label="Open preview")
    previews.record("es", "frames", recent, "local", label="Export")
    previews.record("fr", "stream", recent, "local")
    assert previews.running["es"].source == "stream"
    assert previews.latest["es"][1] == "Export"
    previews.image("es", started, "preview", lambda: "es.png")
    previews.image("fr", started, "preview", lambda: "fr.png")
    previews.image("it", recent, "preview", lambda: "it.png")
    assert previews.ids == {"es", "fr", "it"}
    assert previews.live_ids == {"fr"}
    previews.loaded("fr", started)
    assert "fr" not in previews.loaded_at
    previews.loaded("fr", recent)
    assert previews.loaded_at["fr"] == recent.timestamp()
    assert previews.images["es"] == ("preview", "es.png")
    assert previews.ids == {"es", "fr", "it"}


@pytest.mark.django_db
def test_collapsed_tabs_fetch_labels_from_authorized_tasks_only(snapshot, django_assert_num_queries):
    from django_live_progress.tree import TaskWindow
    from archivebox.progressmonitor.views import Previews

    visible = snapshot
    hidden = Snapshot.objects.create(crawl=snapshot.crawl, url="https://docs.djangoproject.com/", status=Snapshot.StatusChoices.STARTED)
    authorized = Snapshot.objects.filter(pk=visible.pk)
    tasks = TaskWindow(
        authorized,
        job_ids=[str(snapshot.crawl_id)],
        detailed_ids=[],
        queued_fields=("url",),
        hidden_url=lambda key, status: f"?crawl={key}&status={status}",
        job_field="crawl_id",
    )
    displayed = tasks.display(("language",), active_ids=set())
    assert displayed.ids == []
    previews = Previews(["stream"])
    for task in (visible, hidden):
        previews.record(str(task.pk), "stream", timezone.now(), "local")
    with django_assert_num_queries(1):
        tabs = list(previews.tabs(displayed, authorized, fields=("url",)))
    assert [(key, row["url"]) for key, row in tabs] == [(str(visible.pk), visible.url)]
    assert displayed.ids == []
