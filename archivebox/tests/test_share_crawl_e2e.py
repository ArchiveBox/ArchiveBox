"""Exercise the shared post-submit contract over HTTP with a live capture worker."""

from contextlib import ExitStack, contextmanager
from time import monotonic, sleep

import pytest
from django.db.models import Q

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.personas.models import Persona
from archivebox.storage.models import File
from archivebox.tests.test_orm_helpers import use_archivebox_db

from .conftest import (
    cli_env,
    create_admin_and_token,
    get_free_port,
    live_api_request,
    run_archivebox_cmd,
    run_crawl_setup_hook,
    stop_archivebox_process,
    wait_for_live_api,
    wait_for_log,
)


EDIT_OPTIONS = {"delete_existing_snapshots": None, "update_existing_snapshots": True, "status": "started"}
pytestmark = pytest.mark.django_db(transaction=True)


@contextmanager
def share_server(cwd):
    port = get_free_port()
    token = create_admin_and_token(cwd)
    env = cli_env(
        PYTHONUNBUFFERED="1",
        live=True,
        server=True,
        port=port,
        PLUGINS="wget,parse_html_urls",
        CRAWL_ALGORITHM="urls-all-at-once",
    )
    # cli_env pins both timeouts above the persona in the precedence order.
    # Let the worker resolve the persona and the derived downloader timeout.
    env.pop("TIMEOUT")
    env.pop("WGET_TIMEOUT")

    def request(method, path, **kwargs):
        response = live_api_request(port, method, path, api_token=token, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    def completed(crawl_id):
        deadline = monotonic() + 120
        while monotonic() < deadline:
            assert proc.poll() is None, (cwd / "runner.log").read_text()[-2000:]
            crawl = Crawl.objects.get(pk=crawl_id)
            if crawl.status == "sealed" and not crawl.retry_at and crawl.snapshot_set.exists():
                return crawl
            sleep(0.1)
        # Read the final database state even when the deadline passed before the first poll.
        crawl = Crawl.objects.get(pk=crawl_id)
        pytest.fail(f"Crawl did not finish: {crawl.status}, {list(crawl.snapshot_set.values_list('url', 'status'))}")

    with ExitStack() as stack:
        # Run the actual HTTP server and runner independently so a supervisor
        # restart cannot mask a stalled or crashing runner during the edits.
        for name, args in (
            ("api", ["manage", "runserver", f"127.0.0.1:{port}", "--noreload"]),
            ("runner", ["run", "--daemon", "--no-stdin"]),
        ):
            log = stack.enter_context((cwd / f"{name}.log").open("w"))
            proc = run_archivebox_cmd(args, cwd=cwd, env=env, wait=False, start_new_session=True, stdout=log, stderr=log)
            stack.callback(stop_archivebox_process, proc)
        wait_for_log(cwd / "api.log", "Listening on TCP address")
        wait_for_live_api(port)
        stack.enter_context(use_archivebox_db(cwd))
        yield request, completed


def test_share_crawl_edits_and_removal(initialized_archive, recursive_test_site, cached_abxpkg_lib_dir):
    cwd = initialized_archive
    root = recursive_test_site["root_url"]
    children = set(recursive_test_site["child_urls"])

    def check_capture(snapshot, persona):
        result = snapshot.archiveresult_set.get(plugin="wget", status="succeeded")
        # The live crawl row is mutable. The process configuration records
        # which persona the worker actually used when it executed the hook.
        assert result.process.config_set.get_config()["ACTIVE_PERSONA"] == persona
        assert (snapshot.output_dir / "index.jsonl").is_file()
        assert any((snapshot.output_dir / "wget").rglob("*.html"))
        return result.pk, result.process_id

    with share_server(cwd) as (request, completed):
        add = request("post", "/api/v1/cli/add", json={"urls": [root], "persona": "Anonymous", "depth": 0})
        assert add["result"]["supports_crawl_edits"] is True
        crawl_id = add["result"]["crawl_id"]
        path = f"/api/v1/crawls/crawl/{crawl_id}"
        assert request("get", path)["id"] == crawl_id
        crawl = completed(crawl_id)
        initial = crawl.snapshot_set.get()
        assert initial.depth == 0 and crawl.persona.name == "Anonymous"
        # BEFORE_QUEUE rules can extend discovery filters for this attempt.
        # A later run must evaluate those rules against its own persona.
        assert not crawl.config_overrides()
        original_capture = check_capture(initial, "Anonymous")
        crawl_dir = crawl.output_dir
        # This collection has exactly one submission. Include every abx-dl
        # hook, even if it was never linked to an ArchiveResult.
        executions = Process.objects.filter(Q(process_type="hook") | Q(pwd__startswith=f"{crawl_dir}/"))
        # Exercise real setup processes without repeating the entire edit
        # sequence in a second browser crawl. Setup has no ArchiveResult.
        setup = run_crawl_setup_hook(initial, cached_abxpkg_lib_dir)
        assert executions.filter(pk=setup.pk, archiveresult__isnull=True).exists()
        shared = set(Process.objects.exclude(pk__in=executions).values_list("pk", flat=True))
        assert shared and executions.filter(process_type="binary").exists()
        retired = {}
        results = set()
        processes = set()
        for edit in [
            {"tags": ["reading"]},
            {"tags": ["reading", "history"]},
            {"tags": ["history"]},
            {"persona": "Work", "max_depth": 0},
            {"max_depth": 1},
            {"persona": "Private", "max_depth": 1},
            {"tags": ["books", "read later"]},
        ]:
            before = {s.pk: s.output_dir for s in crawl.snapshot_set.all()}
            replace = "persona" in edit or "max_depth" in edit
            if replace:
                retired.update(before)
                results.update(ArchiveResult.objects.filter(snapshot__crawl=crawl).values_list("pk", flat=True))
                processes.update(executions.values_list("pk", flat=True))
            payload = {**EDIT_OPTIONS, **edit}
            response = request("patch", path, json=payload)
            assert response["id"] == crawl_id
            assert response["update_existing_snapshots"] and response["status"] in ("queued", "started")
            assert response["delete_existing_snapshots"] == replace
            if "persona" in edit:
                assert response["persona_name"] == edit["persona"]
            if replace:
                assert response["max_depth"] == edit["max_depth"]
                assert before and not Snapshot.objects.filter(pk__in=before).exists()
                assert crawl.snapshot_set.filter(url=root, depth=0).exists()
            if "tags" in edit:
                current = crawl.snapshot_set.get(pk=next(iter(before)))
                assert isinstance(edit["tags"], list)
                assert set(current.tags.values_list("name", flat=True)) == set(edit["tags"])
                if not retired:
                    assert current.pk == initial.pk
                    assert check_capture(current, "Anonymous") == original_capture
        crawl = completed(crawl_id)
        assert crawl.persona.name == "Private" and crawl.max_depth == 1
        assert crawl.snapshot_set.count() == len(children) + 1
        final = {s.url: s for s in crawl.snapshot_set.all()}
        assert set(final) == {root, *children}
        for url, snapshot in final.items():
            assert snapshot.depth == (0 if url == root else 1)
            assert snapshot.status == "sealed" and snapshot.crawl.persona.name == "Private"
            assert set(snapshot.tags.values_list("name", flat=True)) == {"books", "read later"}
            check_capture(snapshot, "Private")

        def assert_removed():
            assert not Snapshot.objects.filter(pk__in=retired).exists()
            assert not File.objects.filter(snapshot_id__in=retired).exists()
            assert not ArchiveResult.objects.filter(pk__in=results).exists()
            for pk, directory in retired.items():
                assert not directory.is_symlink()
                if directory.exists():
                    # The sync protocol deliberately keeps a deletion marker.
                    assert {p.name for p in directory.iterdir()} <= {"DELETED_AT.txt"}
                assert not list((crawl_dir / "snapshots").glob(f"*/{pk}"))
            assert not Process.objects.filter(pk__in=processes).exists()
            assert Process.objects.filter(pk__in=shared).count() == len(shared)

        assert_removed()
        # A cookie refresh can restart the same persona after its settings
        # changed. Check the new hook process, not just the editable row.
        retired.update({s.pk: s.output_dir for s in final.values()})
        results.update(ArchiveResult.objects.filter(snapshot__crawl=crawl).values_list("pk", flat=True))
        processes.update(executions.values_list("pk", flat=True))
        persona = crawl.persona
        persona.config = {**persona.config, "CRAWL_MAX_URLS": 25, "TIMEOUT": 75}
        persona.save()
        request("patch", path, json={**EDIT_OPTIONS, "persona": persona.name, "delete_existing_snapshots": True})
        crawl = completed(crawl_id)
        assert crawl.config["CRAWL_MAX_URLS"] == 25
        assert crawl.config["WGET_TIMEOUT"] == 75
        final = {s.url: s for s in crawl.snapshot_set.all()}
        assert set(final) == {root, *children}
        for snapshot in final.values():
            check_capture(snapshot, "Private")
            result = snapshot.archiveresult_set.get(plugin="wget", status="succeeded")
            runtime = result.process.config_set.get_config()
            assert int(runtime["TIMEOUT"]) == result.process.timeout == 75
        assert_removed()
        setup = run_crawl_setup_hook(final[root], cached_abxpkg_lib_dir)
        assert executions.filter(pk=setup.pk, archiveresult__isnull=True).exists()
        retired.update({s.pk: s.output_dir for s in final.values()})
        results.update(ArchiveResult.objects.filter(snapshot__crawl=crawl).values_list("pk", flat=True))
        processes.update(executions.values_list("pk", flat=True))
        deleted = request("delete", path)
        assert deleted["success"] and deleted["crawl_id"] == crawl_id and deleted["deleted_snapshots"] == len(final)
        assert not Crawl.objects.filter(pk=crawl_id).exists()
        assert not Snapshot.objects.exists()
        assert not ArchiveResult.objects.exists()
        assert not crawl_dir.exists()
        assert_removed()
        assert not executions.exists()


def test_share_persona_change_during_download(initialized_archive, blocking_http_server):
    # Prepare both accounts before the worker starts writing leases. SQLite
    # cannot upgrade update_or_create's read transaction after a worker write.
    with use_archivebox_db(initialized_archive):
        # Unchecking login is a privacy correction. The old persona may have
        # published this URL, even while the download is still in progress.
        Persona.objects.update_or_create(name="Work", defaults={"config": {"PERMISSIONS": "public"}})
        Persona.objects.update_or_create(name="Anonymous", defaults={"config": {"PERMISSIONS": "private"}})

    # Keep the origin blocked. A persona change has to stop the old writer
    # before returning, even if its ArchiveResult has not been projected yet.
    with share_server(initialized_archive) as (request, completed):
        add = request("post", "/api/v1/cli/add", json={"urls": [blocking_http_server.url], "persona": "Work", "depth": 0})
        crawl_id = add["result"]["crawl_id"]
        path = f"/api/v1/crawls/crawl/{crawl_id}"
        assert blocking_http_server.request_started.wait(35)
        old = Snapshot.objects.get(crawl_id=crawl_id)
        old_dir = old.output_dir
        try:
            # Loopback URLs are always private, even for a public persona.
            assert old.status == "started" and old.crawl.persona.permissions == "public"
            response = request("patch", path, json={**EDIT_OPTIONS, "persona": "Anonymous"}, timeout=10)
            assert response["delete_existing_snapshots"] and response["persona_name"] == "Anonymous"
            assert not Snapshot.objects.filter(pk=old.pk).exists()
            assert not Process.objects.filter(pwd__startswith=f"{old_dir}/").exists()
            assert not ArchiveResult.objects.filter(snapshot_id=old.pk).exists()
            # Local deletion can remove the directory entirely. Synced archives
            # may retain only their deletion marker, never the captured files.
            assert not old_dir.is_symlink()
            if old_dir.exists():
                assert list(old_dir.iterdir()) == [old_dir / "DELETED_AT.txt"]
        finally:
            blocking_http_server.release_response.set()
        fresh = completed(crawl_id).snapshot_set.get()
        assert fresh.pk != old.pk and fresh.permissions == "private"
        result = fresh.archiveresult_set.get(plugin="wget", status="succeeded")
        assert result.process.config_set.get_config()["ACTIVE_PERSONA"] == "Anonymous"
        assert request("delete", path)["success"]
        assert not Process.objects.filter(process_type="hook").exists()
