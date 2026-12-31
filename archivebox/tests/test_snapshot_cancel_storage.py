"""Cancellation of untouched queue rows must not depend on archive storage."""

import sys

import pytest

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.workers.models import RETRY_AT_MAX


@pytest.mark.django_db
@pytest.mark.parametrize("bulk", [False, True])
def test_crawl_cancellation_wakes_paused_children_without_rescheduling_due_ones(crawl, bulk):
    from django.utils import timezone

    paused, due = crawl.create_snapshots_from_urls()
    assert paused.pause()
    due.refresh_from_db()
    deadline = due.retry_at
    assert deadline <= timezone.now()
    if bulk:
        assert Crawl.objects.filter(pk=crawl.pk).seal() == 1
    else:
        crawl.cancel()

    crawl.refresh_from_db()
    paused.refresh_from_db()
    due.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert paused.is_paused and paused.retry_at == crawl.retry_at
    assert due.status == Snapshot.StatusChoices.QUEUED and due.retry_at == deadline
    assert paused.reconcile_parent_lifecycle() is True
    paused.refresh_from_db()
    assert paused.is_paused and paused.retry_at == RETRY_AT_MAX


@pytest.mark.django_db
def test_cancel_never_started_snapshot_does_not_scan_archive_storage(admin_user):
    crawl = Crawl.objects.create(urls="https://archivebox.io/tests/cancel", created_by=admin_user)
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl)
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    scans = []
    observing = True

    def observe(event, args):
        if observing and event == "os.scandir" and str(args[0]).rstrip("/") == str(output_dir):
            scans.append(args[0])

    sys.addaudithook(observe)
    try:
        crawl.cancel()
        assert snapshot.reconcile_parent_lifecycle() is True
        snapshot.refresh_from_db()
        assert (snapshot.status, snapshot.retry_at) == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX)
        assert snapshot.downloaded_at is None
        assert not snapshot.archiveresult_set.exists()
    finally:
        observing = False
    assert scans == []
    assert list(output_dir.iterdir()) == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    "status,has_result,output_size",
    [("started", False, 0), ("paused", False, 0), ("queued", True, 0), ("queued", False, 14)],
)
def test_cancel_preserves_capture_cleanup_for_started_or_projected_rows(admin_user, status, has_result, output_size):
    crawl = Crawl.objects.create(urls="https://archivebox.io/tests/cancel-partial", created_by=admin_user)
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status=status, output_size=output_size)
    if has_result:
        ArchiveResult.objects.create(snapshot=snapshot, plugin="title", hook_name="on_Snapshot__10_title")
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    pid_file = output_dir / "finished.pid"
    pid_file.write_text("0")
    partial = output_dir / "partial.txt"
    partial.write_text("captured bytes")

    snapshot.cancel()

    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert not pid_file.exists()
    assert partial.read_text() == "captured bytes"


@pytest.mark.django_db
def test_legacy_updated_timestamp_alone_is_not_a_capture(admin_user):
    from django.utils import timezone
    from archivebox.services.snapshot_service import run_snapshot_maintenance

    crawl = Crawl.objects.create(urls="https://archivebox.io/", created_by=admin_user, status=Crawl.StatusChoices.SEALED, retry_at=None)
    # The 0.7 upgrade copied the bookmark's updated field into downloaded_at.
    updated = timezone.now()
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, fs_version="0.9.0", downloaded_at=updated, retry_at=None)
    assert not run_snapshot_maintenance(str(snapshot.id))
    snapshot.refresh_from_db()
    assert (snapshot.status, snapshot.retry_at) == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX)
    assert snapshot.downloaded_at == updated
    assert not snapshot.output_dir.exists()
    assert not snapshot.archiveresult_set.exists()
    assert snapshot.resume()
    crawl.refresh_from_db()
    snapshot.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.QUEUED
    assert snapshot.status == Snapshot.StatusChoices.QUEUED
    assert snapshot.retry_at == crawl.retry_at
