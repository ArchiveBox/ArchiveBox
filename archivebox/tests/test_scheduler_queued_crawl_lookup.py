"""Queued-crawl priority checks must not walk an unrelated running backlog."""

import time
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from archivebox.base_models.models import get_or_create_system_user_pk
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.crawls.base_algorithm import queue_policy


@pytest.mark.django_db
def test_shared_runner_order_tracks_live_machines():
    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.crawls.base_algorithm import preferred_crawl_id
    from archivebox.machine.models import Machine, Process

    now = timezone.now()
    oldest = Crawl.objects.create(urls="https://www.sqlite.org/", status="started", retry_at=now)
    first = Snapshot.objects.create(crawl=oldest, url=oldest.urls, status="queued", retry_at=now)
    Snapshot.objects.create(crawl=oldest, url="https://sqlite.org/docs.html", status="queued", retry_at=now)
    new = Crawl.objects.create(urls="https://www.rust-lang.org/", status="queued", retry_at=now)
    pending = Snapshot.objects.filter(status="queued", retry_at__lte=now)
    assert preferred_crawl_id(pending) is None  # normal newest-first admission
    assert queue_policy().next_task(pending) is None

    # The current host sorts after both peers. Expired heartbeats should
    # restore its normal priority without changing any machine settings.
    machine = Machine.current()
    for index in (1, 2):
        peer = Machine.objects.get(pk=machine.pk)
        peer.pk = f"{index:032x}"
        peer.guid = f"peer-{index}"
        peer.save(force_insert=True)
        runner = Process.objects.create(
            machine=peer,
            process_type="orchestrator",
            worker_type=RUNNER_ACTIVE_WORKER_TYPE,
            status="running",
        )
        if index == 1:
            assert preferred_crawl_id(pending) == oldest.pk
            assert queue_policy().next_task(pending, preferred=oldest.pk) == first.pk
    # Exercise random selection deterministically by excluding each contender.
    Crawl.objects.filter(pk=new.pk).update(retry_at=now + timedelta(days=1))
    assert preferred_crawl_id(pending) == oldest.pk
    Crawl.objects.filter(pk=new.pk).update(retry_at=now)
    Process.objects.filter(pk=runner.pk).update(env={"CRAWL_ID": oldest.pk.hex}, retry_at=now + timedelta(minutes=1))
    assert preferred_crawl_id(pending) == new.pk
    Process.objects.filter(machine_id__lt=machine.pk).update(modified_at=now - timedelta(minutes=2))
    assert preferred_crawl_id(pending) is None


@pytest.mark.django_db
def test_unparsed_submission_precedes_older_queued_snapshots():
    now = timezone.now()
    previous = Crawl.objects.create(urls="https://www.postgresql.org/", status="queued", retry_at=now - timedelta(minutes=1))
    retry = Snapshot.objects.create(crawl=previous, url=previous.urls, status="queued", retry_at=previous.retry_at)
    # `add --bg` only writes Crawl.urls. A requeued URL can already have
    # a Snapshot, but parsing the new submission must not wait behind it.
    submitted = Crawl.objects.create(urls="https://www.djangoproject.com/", status="queued", retry_at=now)
    pending = Snapshot.objects.filter(status="queued", retry_at__lte=now)
    assert queue_policy().next_task(pending) is None
    assert queue_policy().next_task(pending.filter(crawl=previous), scoped=True) == retry.pk
    assert queue_policy().higher_priority(str(previous.id), [])
    assert not queue_policy().higher_priority(str(submitted.id), [])


@pytest.mark.django_db
def test_empty_queued_crawl_priority_check_does_not_page_started_backlog():
    now = timezone.now()
    crawl = Crawl.objects.create(
        urls="https://example.com/backlog",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.STARTED,
        retry_at=now + timedelta(minutes=1),
    )
    Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://example.com/backlog/{index}",
                timestamp=str(now.timestamp() + index),
                status=Snapshot.StatusChoices.QUEUED,
                retry_at=now - timedelta(hours=1),
            )
            for index in range(10_000)
        ],
        batch_size=1000,
    )
    active_snapshots = Snapshot.objects.filter(
        retry_at__lte=now,
        crawl__status__in=Crawl.RUNNABLE_STATES,
        status__in=Snapshot.RUNNABLE_STATES,
    )
    started = time.perf_counter()
    with CaptureQueriesContext(connection) as queries:
        assert queue_policy().next_task(active_snapshots) is None
        assert not queue_policy().higher_priority(str(crawl.id), [])
    print(f"queued-crawl negative lookup: {len(queries)} queries, {time.perf_counter() - started:.4f}s")
    # With no queued parents, the answer only needs indexed Crawl reads.
    # Walking the thousands of due Snapshot rows is unnecessary scheduler work.
    assert not any('"core_snapshot"' in query["sql"] for query in queries)

    # A queued parent's future claim does not hide its due child. Only the
    # winning parent's children should be ordered, preserving URL FIFO.
    submitted = Crawl.objects.create(
        urls="https://example.com/new/first\nhttps://example.com/new/second",
        created_by_id=crawl.created_by_id,
        status=Crawl.StatusChoices.QUEUED,
        retry_at=now + timedelta(minutes=1),
    )
    first = Snapshot.objects.create(crawl=submitted, url="https://example.com/new/first", retry_at=now - timedelta(seconds=2))
    second = Snapshot.objects.create(crawl=submitted, url="https://example.com/new/second", retry_at=now - timedelta(seconds=1))
    assert queue_policy().next_task(active_snapshots) == first.id
    assert queue_policy().higher_priority(str(crawl.id), [])
    assert not queue_policy().higher_priority(str(submitted.id), [])
    assert not queue_policy().higher_priority(str(crawl.id), [str(first.id), str(second.id)])
    for status in (Crawl.StatusChoices.PAUSED, Crawl.StatusChoices.SEALED):
        submitted.status = status
        submitted.save(update_fields=["status"])
        assert queue_policy().next_task(active_snapshots) is None
        assert not queue_policy().higher_priority(str(crawl.id), [])


@pytest.mark.django_db
def test_idle_runner_prefers_another_host_before_and_after_parsing():
    from archivebox.crawls.base_algorithm import preferred_crawl_id
    from archivebox.machine.models import Process

    now = timezone.now()
    site = "https://www.postgresql.org/"
    active = Crawl.objects.create(urls=site, status="started", retry_at=now)
    Snapshot.objects.create(crawl=active, url=site, status="started", retry_at=now + timedelta(minutes=1))
    newer = Crawl.objects.create(urls=site + "docs/", status="queued", retry_at=now)
    other = Crawl.objects.create(urls="https://www.sqlite.org/", status="queued", retry_at=now - timedelta(seconds=1))
    pending = Snapshot.objects.filter(status="queued", retry_at__lte=now)
    with_owner = Process.objects.create(
        machine=Process.current().machine,
        process_type="orchestrator",
        status="running",
        env={"CRAWL_ID": active.pk.hex},
        retry_at=now + timedelta(minutes=1),
    )
    assert preferred_crawl_id(pending) == other.pk
    # A recursive crawl's next URL can be on a different host from its seed.
    Snapshot.objects.create(crawl=newer, url=site, status="queued", retry_at=now, depth=1)
    Snapshot.objects.create(crawl=other, url="https://www.sqlite.org/docs.html", status="queued", retry_at=now)
    assert preferred_crawl_id(pending) == other.pk
    other.snapshot_set.update(retry_at=now + timedelta(minutes=1))
    assert preferred_crawl_id(pending, spare=True) is None
    # A free machine may still take a separate same-host crawl if nothing
    # else is ready. Stale claims must not bias the next decision.
    assert preferred_crawl_id(pending) == newer.pk
    Process.objects.filter(pk=with_owner.pk).update(retry_at=now)
    assert preferred_crawl_id(pending) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("named", [False, True])
def test_paused_edit_preserves_peer_reservation_until_resume(named, client, api_admin_user, api_headers):
    import os
    from archivebox.crawls.locks import crawl_lifecycle_lock, owned_crawl_ids, queue_crawl_on_machine
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_ui_admin_links import _create_machine

    local = Machine.current()
    peer = _create_machine()
    crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/", created_by=api_admin_user)
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    key = crawl.pk.hex
    previous = os.environ.get("ARCHIVEBOX_MACHINE_ID")
    try:
        os.environ["ARCHIVEBOX_MACHINE_ID"] = str(local.guid) if named else ""
        assert crawl.pause()
        runner = Process.objects.create(machine=peer, process_type="orchestrator", status="running")
        queue_crawl_on_machine(key, peer.pk, parent_id=runner.pk)
        with crawl_lifecycle_lock(key, blocking=False) as edit:
            assert not edit
        queue_crawl_on_machine(key, peer.pk)
        reservation = Process.objects.get(status="queued", env__CRAWL_ID=key)
        with crawl_lifecycle_lock(key, blocking=False, capture=True) as capture:
            assert not capture
        with crawl_lifecycle_lock(key, blocking=False) as edit:
            assert edit
            assert owned_crawl_ids(live_only=True).filter(crawl_id=key).exists()
            assert crawl.resume()
        # A depth edit must acquire the blocking lock even when retaining
        # snapshots. Simple config edits can run with a live capture.
        response = client.patch(
            f"/api/v1/crawls/crawl/{key}",
            data={"max_depth": 2, "delete_existing_snapshots": False},
            content_type="application/json",
            **api_headers,
        )
        assert response.status_code == 200, response.content
        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.max_depth == 2
        assert crawl.status == snapshot.status == "queued"
        reservation.refresh_from_db()
        assert reservation.parent_id is None and reservation.machine_id == peer.pk
        assert not owned_crawl_ids(live_only=True).filter(crawl_id=key).exists()
        assert owned_crawl_ids().filter(crawl_id=key).exists()
        with crawl_lifecycle_lock(key, blocking=False, capture=True) as capture:
            assert not capture
    finally:
        if previous is None:
            os.environ.pop("ARCHIVEBOX_MACHINE_ID", None)
        else:
            os.environ["ARCHIVEBOX_MACHINE_ID"] = previous


@pytest.mark.django_db(transaction=True)
def test_second_crawl_keeps_independent_claim_on_same_runner():
    import os
    from archivebox.crawls.locks import crawl_lifecycle_lock, owned_crawl_ids
    from archivebox.machine.models import Machine, Process

    first = Crawl.objects.create(urls="https://www.sqlite.org/", status="started")
    second = Crawl.objects.create(urls="https://www.postgresql.org/", status="started")
    runner = Process.current()
    existing_type = runner.process_type
    previous = os.environ.get("ARCHIVEBOX_MACHINE_ID")
    try:
        os.environ["ARCHIVEBOX_MACHINE_ID"] = str(Machine.current().guid)
        runner.process_type = "orchestrator"
        runner.save(update_fields=["process_type"])
        with crawl_lifecycle_lock(str(first.pk), blocking=False) as owner:
            assert owner
            with crawl_lifecycle_lock(str(second.pk), blocking=False, concurrent=True) as extra:
                assert extra
                assert set(owned_crawl_ids(live_only=True).values_list("crawl_id", flat=True)) == {first.pk, second.pk}
                assert Process.objects.get(pk=runner.pk).env["CRAWL_ID"] == first.pk.hex
            assert set(owned_crawl_ids(live_only=True).values_list("crawl_id", flat=True)) == {first.pk}
            assert Process.objects.get(status="queued", env__CRAWL_ID=second.pk.hex).machine_id == runner.machine_id
    finally:
        if previous is None:
            os.environ.pop("ARCHIVEBOX_MACHINE_ID", None)
        else:
            os.environ["ARCHIVEBOX_MACHINE_ID"] = previous
        runner.process_type = existing_type
        runner.save(update_fields=["process_type"])


@pytest.mark.django_db
def test_refill_uses_edited_plugin_concurrency(crawl):
    import asyncio
    from archivebox.config.common import get_config
    from archivebox.crawls.algorithm_urls_all_at_once import AlgorithmURLsAllAtOnce
    from archivebox.plugins.discovery import get_plugin_catalog
    from archivebox.workers.runner import CrawlRunner

    crawl.config = {"CRAWL_MAX_CONCURRENT_SNAPSHOTS": 2}
    crawl.save()
    runner = CrawlRunner(crawl)
    queues = AlgorithmURLsAllAtOnce(get_plugin_catalog().select(["chrome"]), depth=0, window=2, config=get_config(crawl=crawl))
    runner.algorithm = queues
    assert queues.slots == {"git": 2, "wget": 12, "ytdlp": 3, "chrome": 2}
    for limit in (4, 1, 3, 0):
        crawl.config = {**crawl.config, "CRAWL_MAX_CONCURRENT_SNAPSHOTS": limit}
        crawl.save(update_fields=["config"])
        config = get_config(crawl=Crawl.objects.get(pk=crawl.pk))
        assert config.CRAWL_MAX_CONCURRENT_SNAPSHOTS == limit
        asyncio.run(runner.admission_capacity(config))
        assert queues.slots == {"git": 2, "wget": 12, "ytdlp": 3, "chrome": limit or 2}
