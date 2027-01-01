import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from archivebox.core.models import Snapshot
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.crawls.models import Crawl


pytestmark = pytest.mark.django_db(transaction=True)


def test_browser_metadata_respects_only_new_and_reports_capture_owner(client, api_headers):
    url = "https://example.com/browser-deduplication"
    for name in ("Original", "Replacement"):
        persona = client.post(
            "/api/v1/personas/sync",
            data={"extension_persona_id": f"dedupe-{name}", "name": name},
            content_type="application/json",
            **api_headers,
        )
        assert persona.status_code == 200, persona.content

    def submit(only_new, persona):
        queued = client.post(
            "/api/v1/cli/add",
            data={"urls": [url], "only_new": only_new, "persona": persona},
            content_type="application/json",
            **api_headers,
        )
        assert queued.status_code == 200, queued.content
        crawl_id = queued.json()["result"]["crawl_id"]
        metadata = client.post(
            "/api/v1/core/snapshots",
            data={"url": url, "crawl_id": crawl_id},
            content_type="application/json",
            **api_headers,
        )
        assert metadata.status_code == 200, metadata.content
        return crawl_id, metadata.json()

    first_crawl, first = submit(True, "Original")
    second_crawl, reused = submit(True, "Replacement")
    assert second_crawl != first_crawl
    assert reused["id"] == first["id"]
    assert reused["crawl_id"] == first_crawl
    assert reused["persona"] == "Original"
    assert Snapshot.objects.filter(url=url).count() == 1
    forced_crawl, forced = submit(False, "Replacement")
    assert forced["id"] != first["id"]
    assert forced["crawl_id"] == forced_crawl
    assert forced["persona"] == "Replacement"
    assert Snapshot.objects.filter(url=url).count() == 2


def test_snapshot_list_filters_receipt_crawl_before_pagination(client, api_admin_user, api_headers):
    url = "https://example.com/shared-url"
    original = Crawl.objects.create(urls=url, created_by=api_admin_user)
    submitted = Crawl.objects.create(urls=url, created_by=api_admin_user)
    historical = Snapshot.objects.create(url=url, crawl=original)
    owned = [
        Snapshot.objects.create(url=url, crawl=submitted),
        Snapshot.objects.create(url="https://example.com/second-shared-url", crawl=submitted),
    ]
    found = set()
    for offset in (0, 1):
        response = client.get(
            "/api/v1/core/snapshots",
            {"crawl_id": str(submitted.pk), "limit": 1, "offset": offset},
            **api_headers,
        )
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["count"] == 2
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["crawl_id"].replace("-", "") == str(submitted.pk).replace("-", "")
        found.add(item["id"].replace("-", ""))
    assert found == {str(snapshot.pk).replace("-", "") for snapshot in owned}
    assert str(historical.pk).replace("-", "") not in found


def test_snapshot_list_advertises_exact_id_queries_for_result_hydration(client, api_admin_user, api_headers):
    from archivebox.core.models import ArchiveResult

    crawl = Crawl.objects.create(urls="https://archivebox.io/screenshots/", created_by=api_admin_user)
    snapshots = [
        Snapshot.objects.create(url=f"https://archivebox.io/screenshots/?capture={index}", crawl=crawl, status=status)
        for index, status in enumerate(("sealed", "paused", "sealed"))
    ]
    for snapshot in snapshots:
        ArchiveResult.objects.create(snapshot=snapshot, plugin="screenshot", status="succeeded")

    metadata = client.get("/api/v1/core/snapshots", {"status": "sealed"}, **api_headers)
    assert metadata.status_code == 200, metadata.content
    assert metadata.headers["X-ArchiveBox-Snapshot-ID-Query"] == "id__in"
    ids = [str(snapshot.pk) for snapshot in snapshots[:2]]
    hydrated = client.get(
        "/api/v1/core/snapshots",
        {"search_mode": "query", "search": "id__in:" + ",".join(ids), "with_archiveresults": "true", "limit": 2},
        **api_headers,
    )
    assert hydrated.status_code == 200, hydrated.content
    rows = {item["id"]: item for item in hydrated.json()["items"]}
    assert set(rows) == set(ids)
    assert [rows[snapshot_id]["status"] for snapshot_id in ids] == ["sealed", "paused"]
    assert all([result["plugin"] for result in row["archiveresults"]] == ["screenshot"] for row in rows.values())


def test_snapshot_delete_only_queues_cleanup(client, api_headers):
    created = client.post(
        "/api/v1/core/snapshots",
        data={"url": "https://example.com/queued-delete"},
        content_type="application/json",
        **api_headers,
    )
    assert created.status_code == 200, created.content
    snapshot_id = created.json()["id"]
    response = client.delete(f"/api/v1/core/snapshot/{snapshot_id}", **api_headers)
    assert response.status_code == 200, response.content
    assert response.json()["queued_count"] == 1
    assert response.json()["deleted_count"] == 0
    assert Snapshot.objects.get(pk=snapshot_id).status == Snapshot.DELETING_STATE


def test_snapshots_api_filters_status_column(client, api_admin_user, api_headers):
    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by=api_admin_user,
        status=Crawl.StatusChoices.SEALED,
        retry_at=None,
    )
    Snapshot.objects.create(
        url="https://example.com/api-status-queued",
        crawl=crawl,
        status=Snapshot.StatusChoices.QUEUED,
    )
    sealed_snapshot = Snapshot.objects.create(
        url="https://example.com/api-status-sealed",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        retry_at=None,
    )

    response = client.get(
        "/api/v1/core/snapshots",
        {"status": "sealed"},
        **api_headers,
    )
    assert response.status_code == 200, response.content
    payload = response.json()
    items = payload["items"] if isinstance(payload, dict) and "items" in payload else payload
    assert [item["id"] for item in items] == [str(sealed_snapshot.id)]
    assert [item["status"] for item in items] == ["sealed"]


def test_snapshots_api_polls_status_and_modified_range_without_scanning_history(client, api_admin_user, api_headers):
    crawl = Crawl.objects.create(urls="https://example.com", created_by=api_admin_user)
    lower = timezone.now() - timedelta(minutes=2)
    upper = lower + timedelta(minutes=1)
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                url=f"https://example.com/modified-poll/{index}",
                timestamp=str(1700000000 + index),
                crawl=crawl,
                status=Snapshot.StatusChoices.SEALED,
            )
            for index in range(250)
        ],
    )
    Snapshot.objects.filter(crawl=crawl).update(modified_at=lower - timedelta(days=30))
    Snapshot.objects.filter(pk=snapshots[0].pk).update(modified_at=lower)
    Snapshot.objects.filter(pk=snapshots[1].pk).update(modified_at=upper)
    Snapshot.objects.filter(pk=snapshots[2].pk).update(modified_at=lower, status=Snapshot.StatusChoices.STARTED)

    with CaptureQueriesContext(connection) as queries:
        response = client.get(
            "/api/v1/core/snapshots",
            {
                "status": "sealed",
                "modified_at__gte": lower.isoformat(),
                "modified_at__lt": upper.isoformat(),
                "with_archiveresults": "true",
                "limit": 100,
                "offset": 0,
            },
            **api_headers,
        )
    assert response.status_code == 200, response.content
    payload = response.json()
    assert payload["count"] == 1
    assert [item["id"] for item in payload["items"]] == [str(snapshots[0].id)]
    assert payload["items"][0]["archiveresults"] == []

    # Polling an empty/recent window must not read every historical sealed row.
    # Inspect the real API's count and page queries, not a separate ideal query.
    poll_queries = [
        query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"] and '"core_snapshot"."modified_at" >=' in query["sql"]
    ]
    assert len(poll_queries) == 2, poll_queries
    with connection.cursor() as cursor:
        for sql in poll_queries:
            cursor.execute("EXPLAIN QUERY PLAN " + sql)
            plan = " ".join(str(row[-1]) for row in cursor.fetchall())
            assert "status=? AND modified_at>? AND modified_at<?" in plan, plan
            assert "TEMP B-TREE" not in plan, plan
            assert '"config"' not in sql and '"notes"' not in sql, sql


def test_existing_snapshot_metadata_sync_does_not_wait_for_active_crawl(client, api_admin_user, api_headers):
    url = "https://www.python.org/downloads/"
    crawl = Crawl.objects.create(
        urls=url,
        created_by=api_admin_user,
        status=Crawl.StatusChoices.STARTED,
    )
    snapshot = Snapshot.objects.create(
        url=url,
        crawl=crawl,
        title="Original title",
        status=Snapshot.StatusChoices.STARTED,
    )
    lock_acquired = threading.Event()
    response_finished = threading.Event()
    lock_expired = threading.Event()

    def hold_active_crawl_lock():
        with crawl_lifecycle_lock(str(crawl.id)):
            lock_acquired.set()
            if not response_finished.wait(timeout=2):
                lock_expired.set()

    holder = threading.Thread(target=hold_active_crawl_lock)
    holder.start()
    try:
        assert lock_acquired.wait(timeout=1)
        response = client.post(
            "/api/v1/core/snapshots",
            data={
                "url": url,
                "crawl_id": str(crawl.id),
                "depth": 0,
                "title": "Browser title",
                "status": Snapshot.StatusChoices.STARTED,
            },
            content_type="application/json",
            **api_headers,
        )
    finally:
        response_finished.set()
        holder.join(timeout=3)

    assert not lock_expired.is_set(), "metadata sync did not return while the crawl lifecycle lock was held"
    assert response.status_code == 200, response.content
    assert response.json()["id"] == str(snapshot.id)
    snapshot.refresh_from_db()
    assert snapshot.title == "Browser title"


def test_new_snapshot_creation_does_not_open_a_database_transaction(client, api_admin_user, api_headers):
    url = "https://example.com/browser-extension-new-snapshot"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)

    with CaptureQueriesContext(connection) as queries:
        response = client.post(
            "/api/v1/core/snapshots",
            data={
                "url": url,
                "crawl_id": str(crawl.id),
                "depth": 0,
                "status": Snapshot.StatusChoices.QUEUED,
                "tags": ["browser-extension-upload"],
            },
            content_type="application/json",
            **api_headers,
        )

    assert response.status_code == 200, response.content
    assert Snapshot.objects.filter(url=url, crawl=crawl).count() == 1
    tag = Snapshot.objects.get(url=url, crawl=crawl).tags.get(name="browser-extension-upload")
    assert tag.created_by_id == api_admin_user.pk
    if connection.vendor == "sqlite":
        transaction_queries = [query["sql"] for query in queries if query["sql"].strip().upper() in {"BEGIN", "COMMIT"}]
        assert transaction_queries == []


@pytest.mark.parametrize("tag_fields", [{}, {"tags": []}])
def test_new_snapshot_metadata_keeps_crawl_tags_changed_before_insert(client, api_admin_user, api_headers, tag_fields):
    url = "https://news.ycombinator.com/item?id=8863"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user, tags_str="before-edit")
    ready_to_insert = threading.Event()
    edited = threading.Event()

    def pause_before_insert(execute, sql, params, many, context):
        if sql.startswith('INSERT INTO "core_snapshot"'):
            ready_to_insert.set()
            assert edited.wait(timeout=5)
        return execute(sql, params, many, context)

    def post_snapshot():
        try:
            with connection.execute_wrapper(pause_before_insert):
                return Client().post(
                    "/api/v1/core/snapshots",
                    data={"url": url, "crawl_id": str(crawl.pk), **tag_fields},
                    content_type="application/json",
                    **api_headers,
                )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(post_snapshot)
        try:
            assert ready_to_insert.wait(timeout=5)
            # The share sheet updates the crawl, then looks for a snapshot.
            result = client.patch(
                f"/api/v1/crawls/crawl/{crawl.pk}",
                data={"tags": ["after-edit"]},
                content_type="application/json",
                **api_headers,
            )
            assert result.status_code == 200, result.content
            assert not Snapshot.objects.filter(crawl=crawl).exists()
        finally:
            edited.set()
        result = pending.result(timeout=10)

    assert result.status_code == 200, result.content
    assert list(Snapshot.objects.get(crawl=crawl).tags.values_list("name", flat=True)) == ["after-edit"]


@pytest.mark.parametrize("tag_fields", [{}, {"tags": []}])
@pytest.mark.parametrize("edited_tags", [[], ["manual-tag"]])
def test_existing_snapshot_metadata_only_changes_tags_when_supplied(client, api_admin_user, api_headers, tag_fields, edited_tags):
    url = "https://www.python.org/downloads/"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user, tags_str="crawl-default")
    snapshot = Snapshot.objects.create(url=url, crawl=crawl)
    update = client.patch(
        f"/api/v1/core/snapshot/{snapshot.pk}",
        data={"tags": edited_tags},
        content_type="application/json",
        **api_headers,
    )
    assert update.status_code == 200, update.content

    payload = {"url": url, "crawl_id": str(crawl.pk), "title": "Browser title"}
    result = client.post("/api/v1/core/snapshots", data={**payload, **tag_fields}, content_type="application/json", **api_headers)
    assert result.status_code == 200, result.content
    assert result.json()["id"] == str(snapshot.pk)
    snapshot.refresh_from_db()
    assert snapshot.title == "Browser title"
    assert list(snapshot.tags.values_list("name", flat=True)) == edited_tags

    result = client.post(
        "/api/v1/core/snapshots",
        data={**payload, "tags": ["browser-tag"]},
        content_type="application/json",
        **api_headers,
    )
    assert result.status_code == 200, result.content
    assert result.json()["id"] == str(snapshot.pk)
    assert Snapshot.objects.filter(crawl=crawl).count() == 1
    assert list(snapshot.tags.values_list("name", "created_by_id")) == [("browser-tag", api_admin_user.pk)]


def test_new_snapshot_creation_does_not_wait_for_active_crawl(client, api_admin_user, api_headers):
    url = "https://example.com/browser-extension-new-snapshot-active-crawl"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_active_crawl_lock():
        with crawl_lifecycle_lock(str(crawl.id)):
            lock_acquired.set()
            release_lock.wait(timeout=3)

    holder = threading.Thread(target=hold_active_crawl_lock)
    holder.start()
    assert lock_acquired.wait(timeout=1)

    started_at = time.monotonic()
    response = client.post(
        "/api/v1/core/snapshots",
        data={
            "url": url,
            "crawl_id": str(crawl.id),
            "depth": 0,
            "status": Snapshot.StatusChoices.QUEUED,
            "tags": ["browser-extension-upload"],
        },
        content_type="application/json",
        **api_headers,
    )
    elapsed = time.monotonic() - started_at
    release_lock.set()
    holder.join(timeout=3)

    assert response.status_code == 200, response.content
    assert Snapshot.objects.filter(url=url, crawl=crawl).count() == 1
    assert elapsed < 1


def test_snapshot_metadata_requests_do_not_touch_archive_storage(client, api_admin_user, api_headers):
    """Metadata writes and serialization must work without archive storage access."""
    import sys
    import threading
    from pathlib import Path
    from archivebox.config import CONSTANTS

    url = "https://example.com/metadata-without-storage"
    crawl = Crawl.objects.create(urls=url, created_by=api_admin_user)
    storage_calls = []

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
            "stat",
            "lstat",
            "exists",
            "is_dir",
            "is_file",
            "is_symlink",
            "open",
            "mkdir",
            "iterdir",
            "glob",
            "rglob",
            "readlink",
            "symlink_to",
            "unlink",
        }:
            path = frame.f_locals.get("self", frame.f_locals.get("path"))
            if isinstance(path, (str, Path)) and Path(path).is_relative_to(CONSTANTS.ARCHIVE_DIR):
                operation = frame.f_locals.get("mode") if frame.f_code.co_name == "open" else frame.f_code.co_name
                storage_calls.append((operation, Path(path)))

    previous = sys.getprofile()
    thread_profile = threading.getprofile()
    threading.setprofile_all_threads(observe)
    try:
        response = client.post(
            "/api/v1/core/snapshots",
            data={"url": url, "crawl_id": str(crawl.id), "title": "Browser title", "tags": ["browser"]},
            content_type="application/json",
            **api_headers,
        )
        assert response.status_code == 200, response.content
        snapshot_id = response.json()["id"]
        updated = client.post(
            "/api/v1/core/snapshots",
            data={"url": url, "crawl_id": str(crawl.id), "title": "Updated title", "tags": ["browser"]},
            content_type="application/json",
            **api_headers,
        )
        assert updated.status_code == 200, updated.content
        result = client.post(
            "/api/v1/core/archiveresults",
            data={"snapshot_id": snapshot_id, "plugin": "chrome_extension_viewport", "status": "started"},
            **api_headers,
        )
        assert result.status_code == 200, result.content
        result_id = result.json()["id"]
        result_get = client.get(f"/api/v1/core/archiveresult/{result_id}", **api_headers)
        assert result_get.status_code == 200, result_get.content
        assert result_get.json()["output_files"] == {}
        fetched = client.get(f"/api/v1/core/snapshot/{snapshot_id}", **api_headers)
        assert fetched.status_code == 200, fetched.content
        assert fetched.json()["archiveresults"][0]["id"] == result_id
        assert storage_calls == []
        deleted = client.delete(f"/api/v1/core/snapshot/{snapshot_id}", **api_headers)
        assert deleted.status_code == 200, deleted.content
        assert deleted.json()["queued_count"] == 1
    finally:
        threading.setprofile_all_threads(thread_profile)
        sys.setprofile(previous)
    snapshot = Snapshot.objects.get(pk=snapshot_id)
    assert snapshot.title == "Updated title"
    assert snapshot.status == Snapshot.DELETING_STATE
    assert list(snapshot.tags.values_list("name", flat=True)) == ["browser"]
    assert fetched.json()["title"] == "Updated title"
    # Single deletion publishes a marker on commit so sync clients see the
    # request before cleanup. Only parent creation and one exclusive write belong here.
    marker = snapshot.get_storage_path_for_version(snapshot._fs_current_version()) / "DELETED_AT.txt"
    assert storage_calls[-1] == ("x", marker)
    assert all(operation == "mkdir" and path in marker.parents for operation, path in storage_calls[:-1])
    assert marker.read_text() == snapshot.config["_DELETED_AT"]


@pytest.mark.parametrize("with_archiveresults", [False, True])
def test_snapshot_list_batches_tags_and_result_metadata(client, api_admin_user, api_headers, with_archiveresults):
    from archivebox.core.models import ArchiveResult, Tag

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=api_admin_user)
    tag = Tag.objects.create(name="API query budget", created_by=api_admin_user)
    snapshots = [Snapshot.objects.create(url=f"https://news.ycombinator.com/item?id={index}", crawl=crawl) for index in range(10)]
    for index, snapshot in enumerate(snapshots):
        snapshot.tags.add(tag)
        for result_index in range(index % 3):
            ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin="title",
                hook_name=f"on_Snapshot__title_{result_index}",
                status=ArchiveResult.StatusChoices.SUCCEEDED,
                output_str=f"Saved title {index}",
            )

    with CaptureQueriesContext(connection) as queries:
        response = client.get(
            "/api/v1/core/snapshots",
            {"crawl_id": str(crawl.pk), "limit": 10, "with_archiveresults": str(with_archiveresults).lower()},
            **api_headers,
        )
    assert response.status_code == 200, response.content
    items = {item["id"]: item for item in response.json()["items"]}
    assert len(items) == 10
    for index, snapshot in enumerate(snapshots):
        item = items[str(snapshot.pk)]
        assert item["tags"] == [tag.name]
        assert item["num_archiveresults"] == index % 3
        assert len(item["archiveresults"]) == (index % 3 if with_archiveresults else 0)
        assert all(result["created_by_username"] == api_admin_user.username for result in item["archiveresults"])

    # One page must fetch each related collection once, even for snapshots
    # with zero results; counting must not hydrate all result JSON just for totals.
    tag_reads = [query["sql"] for query in queries if 'FROM "core_tag"' in query["sql"]]
    result_reads = [
        query["sql"] for query in queries if query["sql"].lstrip().startswith("SELECT") and 'FROM "core_archiveresult"' in query["sql"]
    ]
    assert len(tag_reads) == 1, tag_reads
    assert len(result_reads) == 1, result_reads
