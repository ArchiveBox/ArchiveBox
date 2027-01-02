"""Scheduler polling uses bounded queue reads and scalar schedule metadata."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

pytestmark = pytest.mark.django_db(transaction=True)


def test_full_seed_batch_does_not_reread_the_url_queue_on_completion(admin_user):
    from archivebox.crawls.models import Crawl
    from archivebox.services.snapshot_service import _crawl_limit_stop_reason

    urls = ["https://www.postgresql.org/", "https://www.djangoproject.com/"]
    crawl = Crawl.objects.create(
        urls="\n".join(urls),
        created_by=admin_user,
        config={"CRAWL_MAX_URLS": len(urls), "CRAWL_MAX_SIZE": 0, "CRAWL_TIMEOUT": 0},
    )
    assert len(crawl.create_discovered_snapshots(None, [{"url": url} for url in urls], depth=0)) == len(urls)
    assert crawl.limit_stop_reason() == "crawl_max_urls"
    with CaptureQueriesContext(connection) as queries:
        reason = _crawl_limit_stop_reason(crawl)
    assert not any('FROM "core_snapshot"' in query["sql"] for query in queries)
    assert reason == ""


def test_seed_batch_inherits_crawl_defaults_in_one_insert(admin_user):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    urls = ["https://arxiv.org/abs/1706.02633", "https://www.djangoproject.com/", "https://www.postgresql.org/"]
    crawl = Crawl.objects.create(urls="\n".join(urls), created_by=admin_user, tags_str="reading", config={"PERMISSIONS": "private"})
    with CaptureQueriesContext(connection) as queries:
        snapshots = crawl.create_discovered_snapshots(None, [{"url": url} for url in urls], depth=0)

    assert [snapshot.url for snapshot in snapshots] == urls
    assert list(Snapshot.objects.filter(crawl=crawl).order_by("id").values_list("url", "permissions", "tags__name")) == [
        (url, "private", "reading") for url in urls
    ]
    assert len([q for q in queries if q["sql"].startswith("INSERT") and 'INTO "core_snapshot" ' in q["sql"]]) == 1


def test_discovered_links_share_one_insert_and_keep_their_parent(admin_user):
    from archivebox.crawls.models import Crawl

    root = "https://github.com/ArchiveBox/ArchiveBox/wiki/Web-Archiving-Community"
    urls = ["https://news.ycombinator.com/item?id=18728546", "https://news.ycombinator.com/item?id=18876685"]
    crawl = Crawl.objects.create(
        urls=root,
        max_depth=1,
        created_by=admin_user,
        tags_str="reading",
        config={"PERMISSIONS": "private", "CRAWL_MAX_URLS": 3},
    )
    parent = crawl.create_snapshots_from_urls()[0]
    with CaptureQueriesContext(connection) as queries:
        children = crawl.create_discovered_snapshots(parent, [{"url": url} for url in urls], depth=1)

    assert [child.url for child in children] == urls
    assert list(
        crawl.snapshot_set.filter(parent_snapshot=parent).order_by("id").values_list("url", "depth", "permissions", "tags__name"),
    ) == [(url, 1, "private", "reading") for url in urls]
    assert len([q for q in queries if q["sql"].startswith("INSERT") and 'INTO "core_snapshot" ' in q["sql"]]) == 1


def test_same_page_headings_do_not_consume_crawl_capacity(admin_user):
    from archivebox.crawls.models import Crawl

    root = "https://github.com/ArchiveBox/ArchiveBox/wiki/Web-Archiving-Community"
    guide = "https://github.com/ArchiveBox/ArchiveBox#quickstart"
    crawl = Crawl.objects.create(
        urls=root,
        max_depth=1,
        created_by=admin_user,
        config={"PERMISSIONS": "private", "CRAWL_MAX_URLS": 2},
    )
    parent = crawl.create_snapshots_from_urls()[0]
    records = [{"url": root + "#reading-list"}, {"url": root + "#contents"}, {"url": guide}]
    assert [s.url for s in crawl.create_discovered_snapshots(parent, records, depth=1)] == [guide]
    assert crawl.create_discovered_snapshots(parent, records, depth=1) == []


def test_public_seed_batch_resolves_once_per_host_before_writing(initialized_archive):
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    # Python audit hooks live until process exit. Observe the real resolver
    # and SQLite connection in a fresh CLI process without changing either.
    script = """
import sys
from django.db import connection
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.misc.util import is_public_target
urls = ["https://www.postgresql.org/", "https://www.postgresql.org/docs/", "http://127.0.0.1/"]
calls = []
db = connection.connection
def audit(event, args):
    if event == "socket.getaddrinfo" and args[0] == "www.postgresql.org":
        calls.append(db.in_transaction)
sys.addaudithook(audit)
for permission in ("public", "private"):
    crawl = Crawl.objects.create(urls="\\n".join(urls), config={"PERMISSIONS": permission, "ONLY_NEW": False})
    snapshots = crawl.create_discovered_snapshots(None, [{"url": url} for url in urls], depth=0)
    assert [s.permissions for s in snapshots] == [permission, permission, "private"]
    assert calls == [False], calls
assert is_public_target(urls[0])
assert calls == [False, False], calls

# Direct ORM imports and bulk permission changes also bypass individual saves.
# Each operation must resolve afresh, but only once per public host.
for permission in ("public", "private"):
    calls.clear()
    crawl = Crawl.objects.create(urls="\\n".join(urls), config={"PERMISSIONS": permission})
    start = 1800000000 if permission == "public" else 1810000000
    rows = Snapshot.objects.bulk_create([Snapshot(crawl=crawl, url=url, timestamp=str(start + i)) for i, url in enumerate(urls)])
    assert calls == ([False] if permission == "public" else []), calls
    assert list(crawl.snapshot_set.order_by("id").values_list("permissions", flat=True)) == [permission, permission, "private"]
    calls.clear()
    for row in rows:
        row.config = {"PERMISSIONS": "public"}
    Snapshot.objects.bulk_update(rows, ["config"])
    assert list(crawl.snapshot_set.order_by("id").values_list("permissions", flat=True)) == ["public", "public", "private"]
    assert calls == [False], calls
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=initialized_archive, env=cli_env())
    assert result.returncode == 0, result.stderr


def test_idle_runner_does_not_import_capture_services(initialized_archive):
    import subprocess
    import sys

    from archivebox.tests.conftest import cli_env

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; "
            "from archivebox.config.django import setup_django; setup_django(); "
            "from archivebox.workers.runner import run_pending_crawls; "
            "assert run_pending_crawls(daemon=False) == 0; "
            "assert not {'abx_dl.events', 'abx_dl.orchestrator', 'abx_dl.cli', 'abxpkg.binary_service'} & sys.modules.keys()",
        ],
        cwd=initialized_archive,
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_idle_runner_checks_each_empty_queue_once():
    from archivebox.workers.runner import run_pending_crawls

    with CaptureQueriesContext(connection) as queries:
        assert run_pending_crawls(daemon=False) == 0

    for table in ("core_snapshot", "crawls_crawl"):
        due_reads = [query["sql"] for query in queries if f'FROM "{table}"' in query["sql"] and f'"{table}"."retry_at" <=' in query["sql"]]
        assert len(due_reads) == 1, due_reads


def test_schedule_last_run_reads_timestamp_without_crawl_intake():
    from archivebox.crawls.models import Crawl, CrawlSchedule

    created_at = timezone.now() - timedelta(days=1)
    intake = "https://example.com/scheduled\n" * 40000
    template = Crawl.objects.create(urls=intake, created_at=created_at, status=Crawl.StatusChoices.SEALED, retry_at=None)
    schedule = CrawlSchedule.objects.create(template=template, schedule="0 0 * * *")
    previous_run = Crawl.objects.create(
        urls=intake,
        schedule=schedule,
        created_at=created_at + timedelta(hours=1),
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
    )
    with CaptureQueriesContext(connection) as queries:
        assert schedule.last_run_at == previous_run.created_at
    assert len(queries) == 1, queries.captured_queries
    sql = queries[0]["sql"]
    projection = sql.split(" FROM ", 1)[0]
    assert '"created_at"' in projection
    assert '"urls"' not in projection, sql
    assert '"config"' not in projection, sql
    assert Crawl.objects.get(pk=previous_run.pk).urls == intake


def test_idle_queue_check_does_not_hide_new_scoped_snapshot_work():
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import run_pending_crawls
    from archivebox.workers.models import RETRY_AT_MAX

    crawl = Crawl.objects.create(urls="https://example.com/paused", status=Crawl.StatusChoices.PAUSED, retry_at=None)
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url="https://example.com/paused",
        status=Snapshot.StatusChoices.QUEUED,
        retry_at=timezone.now() + timedelta(hours=1),
    )
    assert run_pending_crawls(daemon=False, crawl_id=str(crawl.pk)) == 0
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.QUEUED

    # Cancellation/pause reconciliation can become due after an idle pass.
    # The next pass must re-read the DB even when its parent has no due lease.
    Snapshot.objects.filter(pk=snapshot.pk).update(retry_at=timezone.now())
    assert run_pending_crawls(daemon=False, crawl_id=str(crawl.pk)) == 0
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.PAUSED
    assert snapshot.retry_at == RETRY_AT_MAX


def test_schedule_poll_reuses_latest_run_timestamp_for_one_pass():
    from django.db.models import OuterRef, Subquery
    from archivebox.crawls.models import Crawl, CrawlSchedule

    now = timezone.now()
    template = Crawl.objects.create(urls="https://www.sqlite.org/", status="sealed", retry_at=None, created_at=now - timedelta(days=2))
    schedule = CrawlSchedule.objects.create(template=template, schedule="daily")
    previous = Crawl.objects.create(
        urls=template.urls,
        schedule=schedule,
        status="sealed",
        retry_at=None,
        # Daily means midnight, not 24 hours after the previous run. A run
        # one hour ago can be yesterday when CI executes shortly after midnight.
        created_at=now.replace(hour=0, minute=0, second=0, microsecond=0),
    )
    latest = Crawl.objects.filter(schedule_id=OuterRef("pk")).order_by("-created_at").values("created_at")[:1]
    with CaptureQueriesContext(connection) as queries:
        sampled = CrawlSchedule.objects.select_related("template").annotate(_last_run_created_at=Subquery(latest)).get(pk=schedule.pk)
        assert sampled.last_run_at == previous.created_at
        assert not sampled.is_due(now)
        assert sampled.is_due(now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    assert len(queries) == 1, queries.captured_queries
    # Reusing this object after its own dispatch must see the new durable run.
    dispatched = sampled.enqueue(queued_at=now)
    assert sampled.last_run_at == dispatched.created_at
    # Ordinary reads and the next poll always see work created elsewhere too.
    later = Crawl.objects.create(urls=template.urls, schedule=schedule, created_at=now + timedelta(minutes=1))
    assert schedule.last_run_at == later.created_at
    assert CrawlSchedule.objects.annotate(_last_run_created_at=Subquery(latest)).get(pk=schedule.pk).last_run_at == later.created_at


def test_hook_abort_checks_reuse_crawl_watcher(cached_abxpkg_lib_dir):
    from contextvars import ContextVar

    from asgiref.sync import async_to_sync
    from abx_dl.events import ProcessStartedEvent
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(
        urls="https://www.sqlite.org/",
        config={"PLUGINS": "hashes"},
        created_by_id=get_or_create_system_user_pk(),
    )
    runner = CrawlRunner(crawl, show_progress=False)
    checked = []
    polling = ContextVar("polling", default=False)
    poll_queries = []

    def record_poll(execute, sql, params, many, context):
        # ProcessStarted handlers share Django's thread. asgiref propagates
        # the caller's context, so concurrent process writes stay out of the
        # poll count even when they run between two checks.
        if polling.get():
            poll_queries.append(sql)
        return execute(sql, params, many, context)

    async def poll(times):
        token = polling.set(True)
        try:
            for _ in range(times):
                assert not await runner.abort_requested()
        finally:
            polling.reset(token)

    async def check_started_hook(event: ProcessStartedEvent):
        if event.plugin_name != "hashes":
            return
        # The watcher already owns the database read. Adding active hooks
        # must never multiply it.
        await poll(100)
        checked.append(event.pid)

    # Installation has no watcher yet, so it must read each committed change.
    with connection.execute_wrapper(record_poll):
        async_to_sync(poll)(1)
    assert poll_queries
    poll_queries.clear()
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.SEALED)
    assert async_to_sync(runner.abort_requested)()
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.QUEUED)
    assert not async_to_sync(runner.abort_requested)()
    runner.bus.on(ProcessStartedEvent, check_started_hook)
    with connection.execute_wrapper(record_poll):
        async_to_sync(runner.run)()
    assert checked
    assert not poll_queries
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    snapshot = crawl.snapshot_set.get()
    assert snapshot.status == "sealed"
    result = snapshot.archiveresult_set.get(plugin="hashes")
    assert result.status == "succeeded"
    assert (snapshot.output_dir / "hashes/hashes.json").is_file()


def test_paused_admission_reads_crawl_status_once():
    from asgiref.sync import async_to_sync
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(urls="https://www.postgresql.org/", status=Crawl.StatusChoices.STARTED)
    runner = CrawlRunner(crawl, show_progress=False)
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.PAUSED)
    with CaptureQueriesContext(connection) as queries:
        assert not async_to_sync(runner.wait_for_resource_admission)()
    reads = [q["sql"] for q in queries if 'FROM "crawls_crawl"' in q["sql"]]
    assert len(reads) == 1, reads
    assert '"urls"' not in reads[0]
    # Pausing stops new captures while the watcher lets active hooks finish.
    assert not async_to_sync(runner.cancelled)()
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.SEALED)
    assert not async_to_sync(runner.wait_for_resource_admission)()
    assert async_to_sync(runner.cancelled)()


def test_refill_refreshes_status_and_config_without_crawl_intake():
    from asgiref.sync import async_to_sync
    from archivebox.crawls.models import Crawl
    from archivebox.workers.runner import CrawlRunner

    crawl = Crawl.objects.create(urls="https://www.sqlite.org/\n" * 40000, status=Crawl.StatusChoices.STARTED)
    runner = CrawlRunner(crawl, show_progress=False)
    Crawl.objects.filter(pk=crawl.pk).update(config={"CRAWL_MAX_CONCURRENT_SNAPSHOTS": 4})
    with CaptureQueriesContext(connection) as queries:
        assert not async_to_sync(runner.admission_stopped)(refresh_config=True)
    assert len(queries) == 1, queries.captured_queries
    sql = queries[0]["sql"]
    assert '"urls"' not in sql
    assert '"persona_id"' in sql
    assert runner.task_set.config == {"CRAWL_MAX_CONCURRENT_SNAPSHOTS": 4}
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.PAUSED)
    assert async_to_sync(runner.admission_stopped)(refresh_config=True)
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.STARTED)
    assert not async_to_sync(runner.admission_stopped)(refresh_config=True)
    Crawl.objects.filter(pk=crawl.pk).update(status=Crawl.StatusChoices.SEALED)
    assert async_to_sync(runner.admission_stopped)(refresh_config=True)
