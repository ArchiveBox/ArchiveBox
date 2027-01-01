import json
from datetime import datetime, timedelta
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import cast

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import UserManager
from django.utils import timezone

from archivebox.core.models import ArchiveResult, Snapshot, SnapshotQuerySet
from archivebox.crawls.models import Crawl
from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.tests.test_archive_result_service import _run_shipped_snapshot_hook
from archivebox.workers.models import RETRY_AT_MAX

from .conftest import (
    api_client_request,
    cli_env,
    create_admin_and_token,
    get_crawl_runtime_state,
    get_snapshot_file_text,
    get_free_port,
    init_archive,
    live_api_request,
    run_archivebox_cmd,
    start_archivebox_server,
    stop_server,
    wait_for_live_api,
    wait_for_snapshot_capture,
)


pytestmark = pytest.mark.django_db(transaction=True)
User = get_user_model()
ADMIN_HOST = "admin.archivebox.localhost:5797"


@pytest.fixture
def other_user(db):
    return cast(UserManager, User.objects).create_user(
        username="rssother",
        email="rssother@test.com",
        password="testpassword",
    )


def stop_runner_worker(cwd: Path) -> None:
    script = """
from archivebox.workers.supervisord_util import supervisord
from django_supervisord_takeover.supervisord_util import stop_worker
supervisor = supervisord().get_existing_supervisord_process()
assert supervisor is not None
stop_worker(supervisor, "worker_runner")
print("stopped")
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=cwd, timeout=60)
    assert result.returncode == 0, result.stderr or result.stdout


def seed_paused_crawl(client, cwd: Path, api_token: str, url: str, tag: str) -> tuple[str, str]:
    from archivebox.workers.runner import run_due_snapshot

    with use_archivebox_db(cwd):
        response = api_client_request(
            client,
            "post",
            "/api/v1/crawls/crawls",
            api_token=api_token,
            payload={
                "urls": [url],
                "max_depth": 0,
                "tags": [tag],
                "config": {"PLUGINS": "wget", "URL_ALLOWLIST": r"127\.0\.0\.1[:/].*"},
            },
        )
        assert response.status_code == 200, response.content.decode()
        crawl_id = json.loads(response.content.decode())["id"]
        crawl = Crawl.objects.get(id=crawl_id)
        snapshot = Snapshot.objects.create(url=url, crawl=crawl, status=Snapshot.StatusChoices.QUEUED, retry_at=timezone.now())
        pause_response = api_client_request(
            client,
            "patch",
            f"/api/v1/crawls/crawl/{crawl_id}",
            api_token=api_token,
            payload={"action": "pause"},
        )
        assert pause_response.status_code == 200, pause_response.content.decode()
        assert run_due_snapshot(snapshot, lock_seconds=60)
        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.PAUSED
        assert crawl.retry_at == RETRY_AT_MAX
        assert snapshot.status == Snapshot.StatusChoices.PAUSED
        assert snapshot.retry_at == RETRY_AT_MAX
        return str(crawl_id), str(snapshot.id)


def make_snapshot(*, user, url: str, title: str, bookmarked_at: datetime):
    crawl = Crawl.objects.create(urls=url, created_by=user)
    snapshot = Snapshot.objects.create(
        url=url,
        title=title,
        crawl=crawl,
        bookmarked_at=bookmarked_at,
    )
    return crawl, snapshot


def test_basic_success_case_request(client, tmp_path, api_admin_user, api_headers):
    crawl = Crawl.objects.create(urls="https://example.com/crawl-detail", created_by=api_admin_user)

    response = client.get(f"/api/v1/crawls/crawl/{crawl.id}", **api_headers)

    assert response.status_code == 200, response.content


def test_create_crawl_rejects_multiline_url_item(client, api_headers):
    response = client.post(
        "/api/v1/crawls/crawls",
        data=json.dumps({"urls": ["https://example.com/one\nhttps://example.net/two"]}),
        content_type="application/json",
        **api_headers,
    )

    assert response.status_code == 400, response.content
    assert not Crawl.objects.exists()


def test_create_crawl_marks_structured_urls_as_url_list(client, api_headers):
    response = client.post(
        "/api/v1/crawls/crawls",
        data=json.dumps({"urls": ["https://example.com/one"], "config": {"PLUGINS": "title"}}),
        content_type="application/json",
        **api_headers,
    )

    assert response.status_code == 200, response.content
    crawl = Crawl.objects.get()
    assert crawl.urls == "https://example.com/one"
    assert crawl.config["PARSER"] == "url_list"


def test_create_crawl_preserves_explicit_parser(client, api_headers):
    response = client.post(
        "/api/v1/crawls/crawls",
        data=json.dumps({"urls": ["https://example.com/one"], "config": {"PARSER": "txt"}}),
        content_type="application/json",
        **api_headers,
    )

    assert response.status_code == 200, response.content
    assert Crawl.objects.get().config["PARSER"] == "txt"


def test_start_queued_crawl_prioritizes_pending_work(client, api_admin_user, api_headers):
    from archivebox.crawls.base_algorithm import queue_policy

    later = timezone.now() + timedelta(hours=1)
    crawl = Crawl.objects.create(urls="https://www.python.org/", created_by=api_admin_user, retry_at=later)
    done = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="sealed", retry_at=None)
    pending = Snapshot.objects.create(crawl=crawl, url="https://www.python.org/about/", retry_at=later)
    other = Crawl.objects.create(urls="https://go.dev/", created_by=api_admin_user)
    Snapshot.objects.create(crawl=other, url=other.urls)

    def start(job):
        return client.patch(f"/api/v1/crawls/crawl/{job.pk}", data={"action": "start"}, content_type="application/json", **api_headers)

    response = start(crawl)
    assert response.status_code == 200, response.content
    crawl.refresh_from_db()
    pending.refresh_from_db()
    done.refresh_from_db()
    assert crawl.status == "queued" and crawl.retry_at == pending.retry_at <= timezone.now()
    assert done.status == "sealed" and done.retry_at is None
    due = Snapshot.objects.filter(status="queued", retry_at__lte=timezone.now())
    assert queue_policy().next_task(due) == pending.pk

    fresh = Crawl.objects.create(urls="https://www.djangoproject.com/", created_by=api_admin_user, retry_at=later)
    assert start(fresh).status_code == 200
    fresh.refresh_from_db()
    assert pending.retry_at < fresh.retry_at <= timezone.now()
    assert queue_policy().next_task(due) is None  # runner takes the unparsed parent first
    assert fresh.pause()
    assert start(fresh).status_code == 409
    fresh.refresh_from_db()
    assert fresh.status == "paused"


def test_affinity_edit_releases_only_the_previous_reservation(client, api_admin_user, api_headers):
    from archivebox.crawls.locks import queue_crawl_on_machine
    from archivebox.machine.models import Machine, Process

    machine = Machine.current()
    crawl = Crawl.objects.create(urls="https://sbcl.org/news.html", created_by=api_admin_user)
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    assert crawl.pause()
    queue_crawl_on_machine(str(crawl.pk), machine.pk)
    reservation = Process.objects.get(status="queued", env__CRAWL_ID=str(crawl.pk))
    assert reservation.parent_id is None
    pin = f"~guid:{machine.guid}"
    started = monotonic()
    response = client.patch(
        f"/api/v1/crawls/crawl/{crawl.pk}",
        data={"action": "pause", "config": {"CRAWL_AFFINITY": pin}, "delete_existing_snapshots": False},
        content_type="application/json",
        **api_headers,
    )
    assert response.status_code == 200, response.content
    assert monotonic() - started < 5
    assert not Process.objects.filter(pk=reservation.pk).exists()
    crawl.refresh_from_db()
    snapshot.refresh_from_db()
    assert crawl.config["CRAWL_AFFINITY"] == pin
    assert crawl.is_paused and snapshot.status == Snapshot.StatusChoices.PAUSED


def test_crawl_pause_wins_over_concurrent_runner_lease(api_admin_user):
    crawl = Crawl.objects.create(urls="https://example.com/crawl-pause-race", created_by=api_admin_user)
    claimed_until = timezone.now() + timedelta(seconds=60)
    Crawl.objects.filter(pk=crawl.pk).update(retry_at=claimed_until)

    assert crawl.pause() is True

    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.PAUSED
    assert crawl.retry_at == RETRY_AT_MAX


def test_crawl_pause_resume_api_leaves_archiveresult_facts_unchanged(
    request,
    tmp_path,
    client,
    blocking_http_server,
):
    init_archive(tmp_path)
    api_token = create_admin_and_token(tmp_path)

    with use_archivebox_db(tmp_path):
        crawl_response = api_client_request(
            client,
            "post",
            "/api/v1/crawls/crawls",
            api_token=api_token,
            payload={
                "urls": [blocking_http_server.url],
                "max_depth": 0,
                "tags": ["crawl-archiveresult-pause"],
                "config": {"PLUGINS": "wget,parse_txt_urls", "URL_ALLOWLIST": r"127\.0\.0\.1[:/].*"},
            },
        )
        assert crawl_response.status_code == 200, crawl_response.content.decode()
        crawl_id = json.loads(crawl_response.content.decode())["id"]
        from archivebox.workers.runner import run_due_snapshot

        active_response = api_client_request(
            client,
            "post",
            "/api/v1/core/snapshots",
            api_token=api_token,
            payload={
                "url": blocking_http_server.url,
                "crawl_id": crawl_id,
                "depth": 0,
                "title": "Active child",
                "status": "queued",
            },
        )
        assert active_response.status_code == 200, active_response.content.decode()
        active_snapshot = Snapshot.objects.get(id=json.loads(active_response.content.decode())["id"])

        sealed_response = api_client_request(
            client,
            "post",
            "/api/v1/core/snapshots",
            api_token=api_token,
            payload={
                "url": "https://example.com/already-sealed",
                "crawl_id": crawl_id,
                "depth": 0,
                "title": "Already sealed child",
                "status": "queued",
            },
        )
        assert sealed_response.status_code == 200, sealed_response.content.decode()
        sealed_snapshot_id = json.loads(sealed_response.content.decode())["id"]
        sealed_snapshot = Snapshot.objects.get(id=sealed_snapshot_id)
        from archivebox.config.common import get_config

        lib_dir = get_config().ABXPKG_LIB_DIR
        sealed_snapshot.output_dir.mkdir(parents=True, exist_ok=True)
        (sealed_snapshot.output_dir / "source.txt").write_text("sealed snapshot result remains finished", encoding="utf-8")
        _sealed_process, sealed_done = _run_shipped_snapshot_hook(
            sealed_snapshot,
            plugin="hashes",
            hook_name="on_Snapshot__93_hashes.py",
            lib_dir=lib_dir,
        )
        sealed_snapshot.seal()
        sealed_snapshot.refresh_from_db()
        assert sealed_snapshot.status == Snapshot.StatusChoices.SEALED
        assert sealed_snapshot.retry_at is None

        active_snapshot.output_dir.mkdir(parents=True, exist_ok=True)
        (active_snapshot.output_dir / "source.txt").write_text("parent cascade should not rewrite finished rows", encoding="utf-8")
        _active_done_process, active_done = _run_shipped_snapshot_hook(
            active_snapshot,
            plugin="hashes",
            hook_name="on_Snapshot__93_hashes.py",
            lib_dir=lib_dir,
        )
        now = timezone.now()
        Crawl.objects.filter(pk=crawl_id).update(status=Crawl.StatusChoices.STARTED, retry_at=now)
        Snapshot.objects.filter(pk=active_snapshot.pk).update(
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
            config={"PLUGINS": "wget"},
        )
        active_snapshot.refresh_from_db()
        errors = []

        def run_snapshot():
            try:
                assert run_due_snapshot(active_snapshot, lock_seconds=60) is True
            except BaseException as err:
                errors.append(err)
            finally:
                blocking_http_server.request_started.set()

        runner = Thread(target=run_snapshot, name="archivebox-test-api-crawl-wget-runner")
        runner.start()

        def finish_runner():
            with use_archivebox_db(tmp_path):
                blocking_http_server.release_response.set()
                runner.join()
                assert errors == []

        request.addfinalizer(finish_runner)
        blocking_http_server.request_started.wait()
        assert errors == []
        active_started = ArchiveResult.objects.get(snapshot=active_snapshot, plugin="wget")
        assert active_started.status == ArchiveResult.StatusChoices.STARTED
        active_queued = ArchiveResult.objects.create(
            snapshot=active_snapshot,
            plugin="parse_txt_urls",
            hook_name="on_Snapshot__71_parse_txt_urls",
            status=ArchiveResult.StatusChoices.QUEUED,
        )
        pause_response = api_client_request(
            client,
            "patch",
            f"/api/v1/crawls/crawl/{crawl_id}",
            api_token=api_token,
            payload={"action": "pause"},
        )
        assert pause_response.status_code == 200, pause_response.content.decode()
        assert json.loads(pause_response.content.decode())["status"] == Crawl.StatusChoices.PAUSED

        active_snapshot.refresh_from_db()
        sealed_snapshot.refresh_from_db()
        crawl = Crawl.objects.get(id=crawl_id)
        assert crawl.status == Crawl.StatusChoices.PAUSED
        assert crawl.retry_at == RETRY_AT_MAX
        assert active_snapshot.status == Snapshot.StatusChoices.PAUSED
        assert active_snapshot.retry_at == RETRY_AT_MAX
        assert sealed_snapshot.status == Snapshot.StatusChoices.SEALED
        assert sealed_snapshot.retry_at is None

        unchanged_rows = {
            row.plugin: (row.status, row.retry_at) for row in ArchiveResult.objects.filter(id__in=[active_queued.id, active_started.id])
        }
        assert unchanged_rows["parse_txt_urls"] == (ArchiveResult.StatusChoices.QUEUED, None)
        assert unchanged_rows["wget"] == (ArchiveResult.StatusChoices.STARTED, None)

        assert active_done is not None
        active_done_row = ArchiveResult.objects.get(id=active_done.id)
        assert sealed_done is not None
        sealed_done_row = ArchiveResult.objects.get(id=sealed_done.id)
        active_done_path = Path(active_snapshot.output_dir) / active_done_row.plugin / next(iter(active_done_row.output_files))
        sealed_done_path = Path(sealed_snapshot.output_dir) / sealed_done_row.plugin / next(iter(sealed_done_row.output_files))
        assert active_done_row.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert active_done_row.retry_at is None
        assert active_done_path.is_file()
        assert sealed_done_row.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert sealed_done_row.retry_at is None
        assert sealed_done_path.is_file()

        resume_response = api_client_request(
            client,
            "patch",
            f"/api/v1/crawls/crawl/{crawl_id}",
            api_token=api_token,
            payload={"action": "resume"},
        )
        assert resume_response.status_code == 200, resume_response.content.decode()
        assert json.loads(resume_response.content.decode())["status"] == Crawl.StatusChoices.QUEUED

        active_snapshot.refresh_from_db()
        sealed_snapshot.refresh_from_db()
        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at is not None
        assert crawl.retry_at != RETRY_AT_MAX
        assert active_snapshot.status == Snapshot.StatusChoices.QUEUED
        assert active_snapshot.retry_at is not None
        assert active_snapshot.retry_at != RETRY_AT_MAX
        assert sealed_snapshot.status == Snapshot.StatusChoices.SEALED
        assert sealed_snapshot.retry_at is None

        resumed_rows = {
            row.plugin: (row.status, row.retry_at) for row in ArchiveResult.objects.filter(id__in=[active_queued.id, active_started.id])
        }
        assert resumed_rows == unchanged_rows
        assert ArchiveResult.objects.get(id=active_done.id).status == ArchiveResult.StatusChoices.SUCCEEDED
        assert ArchiveResult.objects.get(id=sealed_done.id).status == ArchiveResult.StatusChoices.SUCCEEDED
        assert active_done_path.is_file()
        assert sealed_done_path.is_file()

        blocking_http_server.release_response.set()
        runner.join()
        assert errors == []
        active_started.refresh_from_db()
        assert active_started.status in (ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS)
        assert ArchiveResult.objects.get(id=active_done.id).status == ArchiveResult.StatusChoices.SUCCEEDED
        assert ArchiveResult.objects.get(id=sealed_done.id).status == ArchiveResult.StatusChoices.SUCCEEDED


@pytest.mark.timeout(240)
def test_crawl_pause_resume_api_survives_server_restart_and_processes_after_resume(client, tmp_path, recursive_test_site):
    init_archive(tmp_path)

    port = get_free_port()
    env = cli_env(port=port, server=True, PLUGINS="wget", SAVE_WGET="True")
    api_token = create_admin_and_token(tmp_path)
    crawl_id, _snapshot_id = seed_paused_crawl(client, tmp_path, api_token, recursive_test_site["root_url"], "pause-resume-e2e")

    try:
        start_archivebox_server(tmp_path, env=env, port=port)
        wait_for_live_api(port)

        paused_state = get_crawl_runtime_state(tmp_path, crawl_id)
        assert paused_state["crawl_status"] == "paused"
        assert paused_state["crawl_retry_at"] == paused_state["retry_at_max"]
        assert len(paused_state["snapshots"]) == 1
        assert paused_state["snapshots"][0]["status"] == "paused"
        assert paused_state["snapshots"][0]["retry_at"] == paused_state["retry_at_max"]

        stop_server(tmp_path)
        start_archivebox_server(tmp_path, env=env, port=port)
        wait_for_live_api(port)

        restarted_state = get_crawl_runtime_state(tmp_path, crawl_id)
        assert restarted_state["crawl_status"] == "paused"
        assert restarted_state["crawl_retry_at"] == restarted_state["retry_at_max"]
        assert restarted_state["snapshots"][0]["status"] == "paused"
        assert restarted_state["snapshots"][0]["retry_at"] == restarted_state["retry_at_max"]
        assert not any(result["status"] == "succeeded" for result in restarted_state["results"])

        stop_runner_worker(tmp_path)
        resume_response = live_api_request(
            port,
            "patch",
            f"/api/v1/crawls/crawl/{crawl_id}",
            api_token=api_token,
            json={"action": "resume"},
            timeout=10,
        )
        assert resume_response.status_code == 200, resume_response.text
        assert resume_response.json()["status"] == "queued"

        stop_server(tmp_path)
        run_result = run_archivebox_cmd(["run", f"--crawl-id={crawl_id}"], cwd=tmp_path, timeout=180, env=env)
        assert run_result.returncode == 0, run_result.stderr or run_result.stdout
        captured_text = get_snapshot_file_text(tmp_path, recursive_test_site["root_url"])
        assert "Root" in captured_text
        assert "About" in captured_text

        final_state = get_crawl_runtime_state(tmp_path, crawl_id)
        assert final_state["snapshots"][0]["status"] == "sealed"
        wget_results = [result for result in final_state["results"] if result["plugin"] == "wget"]
        assert wget_results
        assert any(result["status"] == "succeeded" and result["output_size"] > 0 for result in wget_results)
    finally:
        stop_server(tmp_path)


@pytest.mark.timeout(420)
def test_update_index_only_leaves_paused_snapshot_on_normal_lifecycle_path(client, tmp_path, recursive_test_site):
    init_archive(tmp_path)

    port = get_free_port()
    env = cli_env(port=port, server=True, PLUGINS="wget", SAVE_WGET="True")
    api_token = create_admin_and_token(tmp_path)
    crawl_id, _snapshot_id = seed_paused_crawl(client, tmp_path, api_token, recursive_test_site["root_url"], "paused-index-e2e")

    update_env = cli_env(
        port=port,
        PLUGINS="search_backend_sqlite",
        SEARCH_BACKEND_ENGINE="sqlite",
    )
    update_process = run_archivebox_cmd(
        [
            "update",
            "--index-only",
            "--crawl-id",
            crawl_id,
            "--limit",
            "1",
            "--batch-size",
            "1",
        ],
        cwd=tmp_path,
        env=update_env,
        timeout=120,
    )
    assert update_process.returncode == 0, update_process.stderr

    indexed_state = get_crawl_runtime_state(tmp_path, crawl_id)
    assert indexed_state["crawl_status"] == "paused"
    assert indexed_state["crawl_retry_at"] == indexed_state["retry_at_max"]
    assert indexed_state["snapshots"][0]["status"] == "paused"
    assert indexed_state["snapshots"][0]["retry_at"] == indexed_state["retry_at_max"]
    search_results = [result for result in indexed_state["results"] if result["plugin"] == "search_backend_sqlite"]
    assert search_results == []

    try:
        start_archivebox_server(tmp_path, env=env, port=port)
        wait_for_live_api(port)

        still_paused_state = get_crawl_runtime_state(tmp_path, crawl_id)
        assert still_paused_state["crawl_status"] == "paused"
        assert still_paused_state["snapshots"][0]["status"] == "paused"
        assert not any(result["plugin"] == "wget" and result["status"] == "succeeded" for result in still_paused_state["results"])

        stop_runner_worker(tmp_path)
        resume_response = live_api_request(
            port,
            "patch",
            f"/api/v1/crawls/crawl/{crawl_id}",
            api_token=api_token,
            json={"action": "resume"},
            timeout=10,
        )
        assert resume_response.status_code == 200, resume_response.text
        assert resume_response.json()["status"] == "queued"

        stop_server(tmp_path)
        run_result = run_archivebox_cmd(["run", f"--crawl-id={crawl_id}"], cwd=tmp_path, timeout=240, env=env)
        assert run_result.returncode == 0, run_result.stderr or run_result.stdout
        resumed_state = get_crawl_runtime_state(tmp_path, crawl_id)

        assert resumed_state["snapshots"][0]["status"] == "sealed"
        wget_results = [result for result in resumed_state["results"] if result["plugin"] == "wget"]
        assert any(result["status"] == "succeeded" and result["output_size"] > 0 for result in wget_results)
        captured_text = get_snapshot_file_text(tmp_path, recursive_test_site["root_url"])
        assert "Root" in captured_text
        assert "About" in captured_text
    finally:
        stop_server(tmp_path)


def test_crawl_cancel_api_defers_cleanup_to_runner(client, api_admin_user, api_headers):
    from archivebox.workers.runner import run_due_crawl

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by=api_admin_user,
        status=Crawl.StatusChoices.STARTED,
        retry_at=timezone.now() + timedelta(minutes=5),
    )
    child = Snapshot.objects.create(
        url="https://example.com/cancel-child",
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
        retry_at=timezone.now() + timedelta(minutes=5),
    )
    crawl.output_dir.mkdir(parents=True, exist_ok=True)
    pid_file = crawl.output_dir / "cleanup-test.pid"
    pid_file.write_text("12345")

    response = api_client_request(
        client,
        "patch",
        f"/api/v1/crawls/crawl/{crawl.id}",
        payload={"action": "cancel"},
        headers=api_headers,
    )
    assert response.status_code == 200, response.content

    crawl.refresh_from_db()
    child.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert crawl.retry_at is not None
    assert crawl.retry_at <= timezone.now()
    assert child.status == Snapshot.StatusChoices.STARTED
    assert child.retry_at is not None
    assert child.retry_at <= timezone.now()
    assert pid_file.exists()

    assert run_due_crawl(crawl, lock_seconds=60) is True
    crawl.refresh_from_db()
    assert crawl.retry_at is None
    assert not pid_file.exists()


def test_rest_crawl_delete_removes_crawl_and_snapshot_output_dirs(client, api_admin_user, api_headers):
    url = "https://example.com/delete-path-crawl"

    crawl = Crawl.objects.create(
        urls=url,
        max_depth=0,
        created_by=api_admin_user,
        status=Crawl.StatusChoices.SEALED,
    )
    snapshot = Snapshot.objects.create(
        crawl=crawl,
        url=url,
        depth=0,
        status=Snapshot.StatusChoices.SEALED,
    )
    crawl_dir = Path(crawl.output_dir)
    snapshot_dir = Path(snapshot.output_dir)
    crawl_dir.mkdir(parents=True, exist_ok=True)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (crawl_dir / "delete-path-crawl.txt").write_text("crawl output")
    (snapshot_dir / "delete-path-snapshot.txt").write_text("snapshot output")
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded")
    result.output_dir.mkdir(exist_ok=True)
    (result.output_dir / "title.txt").write_text(url)
    assert crawl_dir.exists()
    assert snapshot_dir.exists()
    pending = Snapshot.objects.create(crawl=crawl, url=url + "/pending")
    queued = Snapshot.objects.filter(pk=pending.pk)
    assert isinstance(queued, SnapshotQuerySet)
    assert queued.request_delete() == 1

    response = client.delete(f"/api/v1/crawls/crawl/{crawl.id}", **api_headers)
    assert response.status_code == 200, response.content.decode()
    assert response.json()["deleted_snapshots"] == 2
    assert not Snapshot.objects.filter(pk=pending.pk).exists()
    assert not Crawl.objects.filter(pk=crawl.pk).exists()
    assert not Snapshot.objects.filter(pk=snapshot.pk).exists()
    assert not ArchiveResult.objects.filter(pk=result.pk).exists()
    assert not crawl_dir.exists()
    assert list(snapshot_dir.iterdir()) == [snapshot_dir / "DELETED_AT.txt"]


@pytest.mark.timeout(120)
def test_cancel_waiting_snapshot_releases_lease_while_same_host_is_busy(initialized_archive, blocking_http_server, recursive_test_site):
    from time import sleep

    port = get_free_port()
    env = cli_env(
        live=True,
        server=True,
        port=port,
        PLUGINS="wget",
        SAVE_WGET="True",
        CRAWL_MAX_CONCURRENT_SNAPSHOTS="2",
        CRAWL_ALGORITHM="urls-all-at-once",
    )
    token = create_admin_and_token(initialized_archive)
    try:
        start_archivebox_server(initialized_archive, port=port, env=env)
        wait_for_live_api(port)
        # The first capture gives admission a real memory measurement before it can overlap the next two.
        urls = [recursive_test_site["root_url"], blocking_http_server.url, blocking_http_server.url + "next"]
        added = live_api_request(port, "post", "/api/v1/cli/add", api_token=token, json={"urls": urls, "depth": 0, "plugins": "wget"})
        assert added.status_code == 200, added.text
        # Both captures must start before we can exercise cancellation. CPU
        # pressure can hold the runner at one slot for ten seconds, so share
        # the origin's startup budget instead of racing the next admission.
        deadline = monotonic() + 35
        assert blocking_http_server.request_started.wait(35)
        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.get(id=added.json()["result"]["crawl_id"])
            while crawl.snapshot_set.filter(status="started").count() != 2 and monotonic() < deadline:
                sleep(0.05)
            assert crawl.snapshot_set.filter(status="started").count() == 2
            busy = ArchiveResult.objects.get(snapshot__crawl=crawl, snapshot__status="started", plugin="wget").snapshot_id
            waiting = crawl.snapshot_set.filter(status="started").exclude(pk=busy).get()
            response = live_api_request(port, "patch", f"/api/v1/core/snapshot/{waiting.pk}", api_token=token, json={"action": "cancel"})
            assert response.status_code == 200, response.text
            deadline = monotonic() + 4
            waiting.refresh_from_db()
            while waiting.retry_at and monotonic() < deadline:
                sleep(0.05)
                waiting.refresh_from_db()
            assert waiting.status == "sealed" and waiting.retry_at is None
            assert not ArchiveResult.objects.filter(snapshot=waiting, plugin="wget").exists()
            assert not blocking_http_server.request_peer_closed()
    finally:
        blocking_http_server.release_response.set()
        stop_server(initialized_archive)


@pytest.mark.timeout(120)
def test_cancel_one_snapshot_stops_wget_and_runs_next_url(initialized_archive, blocking_http_server, recursive_test_site):
    port = get_free_port()
    env = cli_env(live=True, server=True, port=port, PLUGINS="wget", SAVE_WGET="True", CRAWL_MAX_CONCURRENT_SNAPSHOTS="1")
    token = create_admin_and_token(initialized_archive)
    next_url = recursive_test_site["root_url"]
    try:
        start_archivebox_server(initialized_archive, port=port, env=env)
        wait_for_live_api(port)
        added = live_api_request(
            port,
            "post",
            "/api/v1/cli/add",
            api_token=token,
            json={"urls": [blocking_http_server.url, next_url], "depth": 0, "plugins": "wget"},
        )
        assert added.status_code == 200, added.text
        assert blocking_http_server.request_started.wait(35)
        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.get(id=added.json()["result"]["crawl_id"])
            blocked = crawl.snapshot_set.get(url=blocking_http_server.url)
            assert crawl.snapshot_set.get(url=next_url).status == "queued"

        deadline = monotonic() + 4
        response = live_api_request(port, "patch", f"/api/v1/core/snapshot/{blocked.pk}", api_token=token, json={"action": "cancel"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "sealed"
        assert blocking_http_server.request_peer_closed(timeout=max(0, deadline - monotonic()))
        assert "Root" in wait_for_snapshot_capture(initialized_archive, next_url, timeout=40)
        with use_archivebox_db(initialized_archive):
            blocked.refresh_from_db()
            assert blocked.status == "sealed" and blocked.retry_at is None and blocked.downloaded_at is None
            assert (blocked.output_dir / "index.jsonl").stat().st_size > 0
        assert not blocking_http_server.release_response.is_set()
    finally:
        blocking_http_server.release_response.set()
        stop_server(initialized_archive)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("source", ["api", "cli", "admin", "bulk"])
def test_rest_crawl_delete_stops_active_capture_without_waiting_for_origin(client, initialized_archive, blocking_http_server, source):
    port = get_free_port()
    env = cli_env(live=True, server=True, port=port, PLUGINS="wget", SAVE_WGET="True", SEARCH_BACKEND_ENGINE="sqlite")
    api_token = create_admin_and_token(initialized_archive)

    paused_id = None
    if source == "cli":
        # Pause the second selection before starting the runner so that it
        # cannot claim this URL while the test is opening the active request.
        with use_archivebox_db(initialized_archive):
            created = api_client_request(
                client,
                "post",
                "/api/v1/crawls/crawls",
                api_token=api_token,
                payload={"urls": [blocking_http_server.url]},
            )
            assert created.status_code == 200, created.content
            paused_id = created.json()["id"]
            paused = api_client_request(
                client,
                "patch",
                f"/api/v1/crawls/crawl/{paused_id}",
                api_token=api_token,
                payload={"action": "pause"},
            )
            assert paused.status_code == 200, paused.content
            assert paused.json()["status"] == "paused"

    try:
        start_archivebox_server(initialized_archive, port=port, env=env)
        wait_for_live_api(port)
        added = live_api_request(
            port,
            "post",
            "/api/v1/cli/add",
            api_token=api_token,
            json={"urls": [blocking_http_server.url], "depth": 0, "plugins": "wget"},
        )
        assert added.status_code == 200, added.text
        crawl_id = added.json()["result"]["crawl_id"]
        assert blocking_http_server.request_started.wait(35), "wget did not reach the live origin"
        state = get_crawl_runtime_state(initialized_archive, crawl_id)
        assert state["crawl_status"] == Crawl.StatusChoices.STARTED
        # Native wget can reach the origin before its STARTED result is persisted.
        assert not blocking_http_server.request_peer_closed()
        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.get(id=crawl_id)
            snapshot = crawl.snapshot_set.get()
            paths = (Path(crawl.output_dir), Path(snapshot.output_dir))

        # Keep login outside the deadline so it measures deletion alone.
        admin_login = None
        if source in {"admin", "bulk"}:
            from archivebox.tests.test_ui_public_snapshot import _login_admin_over_full_server

            admin_login = _login_admin_over_full_server(port)

        delete_timeout = 7
        delete_deadline = monotonic() + delete_timeout
        if source == "api":
            deleted = live_api_request(port, "delete", f"/api/v1/crawls/crawl/{crawl_id}", api_token=api_token, timeout=delete_timeout)
            assert deleted.status_code == 200, deleted.text
            assert deleted.json()["deleted_snapshots"] == 1
        elif source == "cli":
            assert paused_id is not None
            result = run_archivebox_cmd(
                ["crawl", "delete", "--yes"],
                input="\n".join(json.dumps({"type": "Crawl", "id": pk}) for pk in (crawl_id, paused_id)),
                cwd=initialized_archive,
                env=env,
                check=True,
                timeout=delete_timeout,
            )
            assert "Deleted 2 crawls" in result.stderr
        else:
            assert admin_login is not None
            session, csrf = admin_login
            path = f"/admin/crawls/crawl/{crawl_id}/delete/" if source == "admin" else "/admin/crawls/crawl/"
            data = {"csrfmiddlewaretoken": csrf, "post": "yes"}
            if source == "bulk":
                data.update(action="delete_selected_batched", index="0", _selected_action=crawl_id)
            with session:
                response = session.post(
                    f"http://admin.archivebox.localhost:{port}{path}",
                    data=data,
                    allow_redirects=False,
                    timeout=delete_timeout,
                )
            assert response.status_code == 302, response.text
        assert not blocking_http_server.release_response.is_set()
        # The origin can observe wget's socket close just after DELETE returns.
        assert blocking_http_server.request_peer_closed(timeout=max(0, delete_deadline - monotonic())), (
            "wget is still connected to the blocked origin"
        )
        with use_archivebox_db(initialized_archive):
            assert not Crawl.objects.filter(id=crawl_id).exists()
            if source == "cli":
                assert not Crawl.objects.filter(pk=paused_id).exists()
            assert not Snapshot.objects.filter(pk=snapshot.pk).exists()
        assert not paths[0].exists()
        assert list(paths[1].iterdir()) == [paths[1] / "DELETED_AT.txt"]
    finally:
        blocking_http_server.release_response.set()
        stop_server(initialized_archive)


def test_crawl_as_rss_redirects_to_canonical_snapshots_feed(client, api_token, api_admin_user, other_user):
    crawl, _snapshot = make_snapshot(
        user=api_admin_user,
        url="https://example.com/rss-crawl-feed",
        title="Crawl Feed Snapshot",
        bookmarked_at=timezone.make_aware(datetime(2026, 5, 23, 8, 0, 0)),
    )
    make_snapshot(
        user=other_user,
        url="https://example.com/rss-crawl-other",
        title="Other Crawl Snapshot",
        bookmarked_at=timezone.make_aware(datetime(2026, 5, 23, 9, 0, 0)),
    )

    response = client.get(
        f"/api/v1/crawls/crawl/{crawl.id}",
        {"as_rss": "true", "limit": 50},
        HTTP_HOST=ADMIN_HOST,
        HTTP_X_ARCHIVEBOX_API_KEY=api_token.token,
        follow=True,
    )

    assert response.status_code == 200
    assert response.redirect_chain
    redirect_url = response.redirect_chain[0][0]
    assert redirect_url.startswith("/api/v1/core/snapshots/export/rss?")
    assert f"crawl_id={crawl.id}" in redirect_url
    assert "as_rss" not in redirect_url and "api_key" not in redirect_url
    assert response["Content-Type"].startswith("application/rss+xml")
    body = response.getvalue().decode()
    assert "rss-crawl-feed" in body
    assert "rss-crawl-other" not in body
