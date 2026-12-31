"""Import UI and real standalone connectors against a real static HTTP server."""

from archivebox.tests import user_manager
import json
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from archivebox.tests.conftest import ADMIN_TEST_HOST

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def import_site(tmp_path):
    root = tmp_path / "site"
    root.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    (root / "article.html").write_text("<html><title>Imported article</title><body>Real imported content.</body></html>")
    (root / "feed.xml").write_text(
        f'<rss version="2.0"><channel><title>Reading list</title><item><guid>article-1</guid>'
        f"<title>Imported article</title><link>{url}/article.html</link></item></channel></rss>",
    )
    (root / "links.csv").write_text(f"URL,Title\n{url}/article.html,Imported article\n")
    try:
        yield root, url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_import_catalog_is_rendered_from_real_plugins(admin_client):
    response = admin_client.get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b"Importers" in response.content
    assert b"RSS" in response.content
    assert b"Spreadsheet" in response.content


@pytest.mark.parametrize("scenario", ["failure", "selected-source", "drain"])
def test_importer_cli_reports_outcomes_and_preserves_source_scope(initialized_archive, import_site, scenario):
    from django.test import Client

    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterRun, ImporterSource
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    _, url = import_site
    with use_archivebox_db(initialized_archive):
        user = user_manager().create_superuser(username="importer-cli", password="test-importer-cli")
        client = Client()
        client.force_login(user)
        for name, path in [("First feed", "missing.xml" if scenario != "selected-source" else "feed.xml"), ("Selected feed", "feed.xml")]:
            response = client.post(
                "/admin/importers/new/importer_rss/feed/",
                {"name": name, "setting_IMPORTER_RSS_URL": f"{url}/{path}"},
                HTTP_HOST=ADMIN_TEST_HOST,
            )
            assert response.status_code == 302
        first = ImporterSource.objects.get(name="First feed")
        selected = ImporterSource.objects.get(name="Selected feed")
        if scenario != "failure":
            assert client.post(f"/admin/importers/{first.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
        if scenario == "drain":
            assert client.post(f"/admin/importers/{selected.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302

    args = ["manage", "importers"]
    if scenario != "drain":
        args.extend(["--source", str(first.pk if scenario == "failure" else selected.pk), "--action", "preview", "--once"])
    result = run_archivebox_cmd(args, cwd=initialized_archive, env=cli_env(), timeout=60)
    assert result.returncode == (0 if scenario == "selected-source" else 1), result.stdout + result.stderr
    with use_archivebox_db(initialized_archive):
        first_run = ImporterRun.objects.get(source_id=first.pk)
        if scenario == "selected-source":
            assert first_run.status == ImporterRun.Status.QUEUED
        else:
            assert first_run.status == ImporterRun.Status.FAILED
            assert first_run.items == [] and first_run.crawl_id is None
            assert str(first_run.pk) in result.stderr
            assert "failed" in result.stderr
        if scenario != "failure":
            selected_run = ImporterRun.objects.get(source_id=selected.pk)
            assert selected_run.status == ImporterRun.Status.SUCCEEDED, selected_run.message
            assert [item["url"] for item in selected_run.items] == [f"{url}/article.html"]
            assert selected_run.crawl_id is None
        assert all(source.checkpoint == {} for source in ImporterSource.objects.all())
        assert Crawl.objects.count() == 0


def test_idle_importer_connection_lifetime():
    from threading import Event, current_thread

    from django.db import connection
    from django.db.backends.signals import connection_created

    from archivebox.importers import service
    from archivebox.importers.models import ImporterSource

    connections_opened = 0
    polls = []
    observed = Event()

    def record_query(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if f'FROM "{ImporterSource._meta.db_table}"' in sql:
            polls.append(connections_opened)
            if len(polls) >= 2:
                observed.set()
        return result

    def observe_worker(sender, connection, **kwargs):
        nonlocal connections_opened
        if current_thread().name == "archivebox-importers":
            connections_opened += 1
            if record_query not in connection.execute_wrappers:
                connection.execute_wrappers.append(record_query)

    connection_created.connect(observe_worker)
    try:
        service.tick(daemon=True)
        assert observed.wait(10)
    finally:
        service.shutdown()
        connection_created.disconnect(observe_worker)
    # File-backed SQLite returns its handle to the pool. The same handle
    # can be checked out again, so count Django opens instead of object IDs.
    if connection.vendor == "sqlite" and not getattr(connection, "is_in_memory_db")():
        assert polls[1] == polls[0] + 1
    else:
        assert polls[1] == polls[0]


def test_daemon_discovers_work_after_capture_dispatch_stops_ticking(admin_client, import_site):
    import time

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.importers import service
    from archivebox.importers.models import ImporterSource

    _, url = import_site
    # The capture runner ticks once before entering a potentially long crawl.
    service.tick(daemon=True)
    try:
        response = admin_client.post(
            "/admin/importers/new/importer_rss/feed/",
            {"name": "Concurrent feed", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302
        source = ImporterSource.objects.get(name="Concurrent feed")
        with CaptureQueriesContext(connection) as queries:
            response = admin_client.post(f"/admin/importers/{source.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST)
        if connection.vendor == "sqlite":
            # A read before claiming the source lets a concurrent daemon write
            # invalidate our SQLite snapshot before the UPDATE.
            sql = [query["sql"] for query in queries]
            claim = next(i for i, query in enumerate(sql) if query.startswith(f'UPDATE "{source._meta.db_table}"'))
            assert sql[claim - 1].startswith("BEGIN"), sql[claim - 1]
        assert response.status_code == 302
        run = source.runs.get()
        deadline = time.monotonic() + 20
        while run.status in service.ACTIVE_STATUSES and time.monotonic() < deadline:
            time.sleep(0.1)
            run.refresh_from_db()
        assert run.status == "succeeded", (run.status, run.message)
        assert [item["url"] for item in run.items] == [f"{url}/article.html"]
        source.refresh_from_db()
        assert source.checkpoint == {}
        assert run.crawl_id is None
    finally:
        service.shutdown()


def test_import_preview_and_run_preserve_checkpoint_and_queue_real_crawl(admin_client, import_site):
    from django.urls import reverse

    from archivebox.crawls.models import Crawl
    from archivebox.importers.diagnostics import diagnostics
    from archivebox.importers.models import ImporterRun, ImporterSource
    from archivebox.importers.service import run_next_importer
    from archivebox.personas.models import Persona

    _, url = import_site
    persona = Persona.get_or_create_named("Importer navigation")
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Reading list", "persona": persona.pk, "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50", "schedule": ""},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Reading list")
    response = admin_client.post(f"/admin/importers/{source.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    assert run_next_importer()
    source.refresh_from_db()
    preview = source.runs.get()
    assert preview.status == ImporterRun.Status.SUCCEEDED, preview.message
    assert preview.items[0]["url"] == f"{url}/article.html"
    assert source.checkpoint == {}
    assert Crawl.objects.count() == 0

    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    source.refresh_from_db()
    run = source.runs.get(action="import")
    assert run.status == ImporterRun.Status.SUCCEEDED, run.message
    assert source.checkpoint
    assert run.crawl.status == Crawl.StatusChoices.QUEUED
    from archivebox.workers.runner import run_crawl

    run_crawl(str(run.crawl_id), selected_plugins=["title", "wget"])
    snapshots = list(run.crawl.snapshot_set.all())
    assert len(snapshots) == 1
    assert snapshots[0].url == f"{url}/article.html"
    assert snapshots[0].title == "Imported article"
    assert snapshots[0].archiveresult_set.filter(plugin="wget", status="succeeded").exists()

    persona_url = reverse("admin:personas_persona_change", args=[persona.pk])
    crawl_url = reverse("admin:crawls_crawl_change", args=[run.crawl_id])
    snapshots_url = reverse("admin:core_snapshot_changelist") + f"?crawl_id={run.crawl_id}"
    for path in (source.get_absolute_url(), reverse("importers:run", args=[run.pk])):
        response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        html = response.content.decode()
        assert f'href="{persona_url}"' in html
        assert f'href="{crawl_url}"' in html
        assert f'href="{snapshots_url}"' in html
        assert 'http-equiv="refresh"' not in html
    activity = admin_client.get(reverse("importers:run-activity", args=[run.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert activity.status_code == 200
    assert activity.json()["active"] is False
    assert diagnostics(run)["sessions"] == []
    assert "<dt>AI sessions</dt>" not in activity.json()["html"]

    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    repeat = source.runs.order_by("-created_at").first()
    assert repeat.status == ImporterRun.Status.SUCCEEDED, repeat.message
    assert repeat.items == []
    assert repeat.crawl_id is None


def test_import_routes_require_admin_and_post(admin_client):
    from django.test import Client

    response = Client().get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    response = admin_client.get("/admin/importers/00000000-0000-0000-0000-000000000000/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 405


def test_initial_import_requires_recheck_after_nonempty_preview_becomes_empty(admin_client, import_site):
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Preview evidence", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Preview evidence")
    preview_url = f"/admin/importers/{source.pk}/preview/"
    import_url = f"/admin/importers/{source.pk}/import/"
    assert admin_client.post(preview_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    preview = source.runs.first()
    assert preview.status == "succeeded" and len(preview.items) == 1

    (root / "feed.xml").write_text('<rss version="2.0"><channel><title>Empty feed</title></channel></rss>')
    assert admin_client.post(import_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    failed = source.runs.first()
    assert failed.status == "failed", failed.message
    assert "nonempty preview" in failed.message
    assert failed.request["preview_count"] == 1
    assert failed.items == [] and failed.crawl_id is None
    source.refresh_from_db()
    assert source.checkpoint == {} and Crawl.objects.count() == 0

    # A fresh real empty preview clears the contradiction; empty sources remain
    # supported without weakening the failed first run or changing its progress.
    assert admin_client.post(preview_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    empty_preview = source.runs.first()
    assert empty_preview.status == "succeeded" and empty_preview.items == []
    assert admin_client.post(import_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    empty_import = source.runs.first()
    assert empty_import.status == "succeeded", empty_import.message
    assert empty_import.request["preview_count"] == 0
    assert empty_import.items == [] and empty_import.crawl_id is None
    failed.refresh_from_db()
    assert failed.status == "failed" and Crawl.objects.count() == 0


def test_changed_source_does_not_inherit_the_previous_preview_count(admin_client, import_site):
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Changed source", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Changed source")
    assert admin_client.post(f"/admin/importers/{source.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    assert len(source.runs.first().items) == 1
    (root / "empty.xml").write_text('<rss version="2.0"><channel><title>Another feed</title></channel></rss>')
    response = admin_client.post(
        f"/admin/importers/{source.pk}/edit/",
        {"name": source.name, "setting_IMPORTER_RSS_URL": f"{url}/empty.xml"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    assert admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    run = source.runs.first()
    assert run.status == "succeeded", run.message
    assert "preview_count" not in run.request
    assert run.items == [] and run.crawl_id is None and Crawl.objects.count() == 0


@pytest.mark.parametrize("spreadsheet", [False, True])
def test_importer_excludes_source_from_capture(admin_client, import_site, spreadsheet):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    if spreadsheet:
        plugin = "importer_sheets/rows"
        settings = {"setting_IMPORTER_SHEETS_URL": f"{url}/links.csv", "setting_IMPORTER_SHEETS_COLUMN": "URL"}
        (root / "links.csv").write_text(f"URL,Title\n{url}/links.csv,Source\n")
    else:
        plugin = "importer_rss/feed"
        settings = {"setting_IMPORTER_RSS_URL": f"{url}/feed.xml"}
        (root / "feed.xml").write_text(
            f'<rss version="2.0"><channel><title>Feed</title><item><link>{url}/feed.xml#top</link></item>'
            f"<item><link>{url}/feed.xml?article=1</link></item></channel></rss>",
        )
    response = admin_client.post(
        f"/admin/importers/new/{plugin}/",
        {"name": "Self link", "limit": "50", **settings},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Self link")
    for action in ("preview", "import"):
        response = admin_client.post(f"/admin/importers/{source.pk}/{action}/", HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 302
        assert run_next_importer()
        run = source.runs.get(action=action)
        assert run.status == "succeeded", run.message
        assert [item["url"] for item in run.items] == ([] if spreadsheet else [f"{url}/feed.xml?article=1"])
        if spreadsheet or action == "preview":
            assert run.crawl_id is None
        else:
            assert json.loads(run.crawl.urls)["url"] == f"{url}/feed.xml?article=1"
            assert run.crawl.config["ONLY_NEW"] is True
    source.refresh_from_db()
    assert source.checkpoint


def test_spreadsheet_reordering_and_new_rows(admin_client, import_site):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_sheets/rows/",
        {"name": "Sheet", "setting_IMPORTER_SHEETS_URL": f"{url}/links.csv", "setting_IMPORTER_SHEETS_COLUMN": "URL", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Sheet")
    endpoint = f"/admin/importers/{source.pk}/import/"
    admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    first = source.runs.first()
    assert first.status == "succeeded", first.message
    assert [item["url"] for item in first.items] == [f"{url}/article.html"]
    (root / "links.csv").write_text(f"URL,Title\n{url}/new.html,New\n{url}/article.html,Imported article\n")
    admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    second = source.runs.first()
    assert second.status == "succeeded", second.message
    assert [item["url"] for item in second.items] == [f"{url}/new.html"]
    (root / "links.csv").write_text(f"URL,Title\n{url}/article.html,Imported article\n{url}/new.html,New\n")
    admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    third = source.runs.first()
    assert third.status == "succeeded", third.message
    assert third.items == []


def test_failed_source_does_not_advance_progress_or_create_crawl(admin_client, import_site):
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Feed", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "1"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    source = ImporterSource.objects.get()
    endpoint = f"/admin/importers/{source.pk}/import/"
    admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    source.refresh_from_db()
    checkpoint = source.checkpoint
    assert checkpoint
    (root / "feed.xml").write_text("<html><title>Please sign in</title></html>")
    admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    source.refresh_from_db()
    assert source.runs.first().status == "failed"
    assert source.checkpoint == checkpoint
    assert Crawl.objects.count() == 1


def test_schedule_and_pause_use_one_durable_run(admin_client, import_site):
    from datetime import timedelta

    from django.utils import timezone

    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import enqueue_due, run_next_importer

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Daily", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50", "schedule": "daily"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    ImporterSource.objects.filter(pk=source.pk).update(next_run_at=timezone.now() - timedelta(minutes=1))
    enqueue_due()
    enqueue_due()
    assert source.runs.count() == 1
    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert source.runs.count() == 1
    admin_client.post(f"/admin/importers/{source.pk}/pause/", HTTP_HOST=ADMIN_TEST_HOST)
    source.refresh_from_db()
    assert not source.enabled
    assert source.next_run_at is None
    assert source.runs.get().status == "cancelled"
    assert not run_next_importer()
    admin_client.post(f"/admin/importers/{source.pk}/resume/", HTTP_HOST=ADMIN_TEST_HOST)
    source.refresh_from_db()
    assert source.enabled
    assert source.next_run_at is not None and source.next_run_at > timezone.now()


def test_run_pages_escape_imported_content_and_export_provenance(admin_client, import_site):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    (root / "feed.xml").write_text(
        f'<rss version="2.0"><channel><title>Feed</title><item><title>&lt;script&gt;alert(1)&lt;/script&gt;</title>'
        f"<link>{url}/article.html</link></item></channel></rss>",
    )
    admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Feed", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    source = ImporterSource.objects.get()
    admin_client.post(f"/admin/importers/{source.pk}/preview/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    run = source.runs.get()
    assert run.status == "succeeded", run.message
    for path in (source.get_absolute_url(), f"/admin/importers/runs/{run.pk}/", "/admin/importers/"):
        response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert b"<script>alert(1)</script>" not in response.content
    data = admin_client.get(f"/admin/importers/runs/{run.pk}/items.json", HTTP_HOST=ADMIN_TEST_HOST).json()
    assert data["items"][0]["metadata"]["relationship"] == "feed entry"
    assert "checkpoint" not in data


def test_staff_cannot_access_importers_and_mutations_require_csrf(admin_user):
    from django.test import Client

    staff = user_manager().create_user("importer-staff", is_staff=True, password="testpassword")
    client = Client(enforce_csrf_checks=True)
    client.force_login(staff)
    assert client.get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    client.force_login(admin_user)
    assert client.post("/admin/importers/new/importer_rss/feed/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 403


def test_pause_cancels_a_real_inflight_import(admin_client, blocking_http_server):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Blocked feed", "setting_IMPORTER_RSS_URL": blocking_http_server.url, "limit": 5},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Blocked feed")
    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)

    def run():
        try:
            return run_next_importer()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run)
        try:
            assert blocking_http_server.request_started.wait(20), "Importer did not request its real feed"
            response = admin_client.post(f"/admin/importers/{source.pk}/pause/", HTTP_HOST=ADMIN_TEST_HOST)
            assert response.status_code == 302
            assert pending.result(timeout=20)
        finally:
            blocking_http_server.release_response.set()
    source.refresh_from_db()
    assert source.runs.get().status == "cancelled"
    assert source.checkpoint == {}
    assert not source.enabled
    assert not Crawl.objects.exists()


def test_simple_setup_defaults_and_advanced_errors(admin_client, import_site):
    from archivebox.importers.models import ImporterSource

    _, url = import_site
    path = "/admin/importers/new/importer_rss/feed/"
    response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b"Advanced options" in response.content
    assert b"How to connect" in response.content
    assert [field.name for field in response.context["form"].basic_fields] == ["setting_IMPORTER_RSS_URL"]
    response = admin_client.post(path, {"setting_IMPORTER_RSS_URL": f"{url}/feed.xml"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    assert source.limit == 100
    assert source.name == "RSS & Atom · Feed articles"
    response = admin_client.post(path, {"setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": -1}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.context["form"].advanced_errors
    assert b'class="advanced" open' in response.content


def test_plugin_setup_images_are_real_and_admin_only(admin_client):
    from django.test import Client

    path = "/admin/importers/guide/importers_browser/x_bookmarks/1/"
    assert Client().get(path, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    assert b"".join(response.streaming_content).startswith(b"\x89PNG\r\n\x1a\n")
    assert admin_client.get("/admin/importers/guide/importers_browser/x_bookmarks/100/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


def test_importer_brands_and_setup_assets(admin_client):
    import re
    from html.parser import HTMLParser

    from archivebox.plugins.discovery import get_plugin_catalog

    class NamedElements(HTMLParser):
        def __init__(self, html):
            super().__init__()
            self.elements = []
            self.feed(html)

        def handle_starttag(self, tag, attrs):
            attributes = dict(attrs)
            if "name" in attributes:
                self.elements.append((tag, attributes))

    response = admin_client.get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST)
    html = response.content.decode()
    assert html.count('class="provider-card"') == 8
    providers = {group["name"]: group for group in response.context["providers"]}
    assert len(providers["Google"]["feeds"]) == 4
    assert len(providers["X"]["feeds"]) == 5
    search_title = get_plugin_catalog()["importer_search"].manifest["title"]
    assert [feed.title for feed in providers[search_title]["feeds"]] == [
        "Kagi Search Results",
        "Brave Search Results",
        "DuckDuckGo Search Results",
        "Exa Search Results",
    ]
    icons = re.findall(r'class="brand-icon" src="([^"]+)"', html)
    assert len(icons) == 7
    for url in icons:
        image = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert image.status_code == 200
        assert image["Content-Type"].startswith("image/")
        assert b"".join(image.streaming_content)
    assert 'action="/admin/importers/custom/" class="custom-importer"' in html

    setup = admin_client.get("/admin/importers/new/importers_browser/x_bookmarks/", HTTP_HOST=ADMIN_TEST_HOST)
    html = setup.content.decode()
    assert '<details class="advanced" >' in html
    basic, advanced = html.split('<details class="advanced"', 1)
    assert 'name="persona"' in basic
    assert 'name="setting_IMPORTERS_BROWSER_ACCOUNT"' not in basic
    advanced = advanced.split("</details>", 1)[0]
    # Parse elements, not selector strings in the tag editor's inline script.
    # The CSRF lookup mentions name="csrfmiddlewaretoken" but is not a field.
    setup_basic = basic.split('<form method="post" class="card form-card">', 1)[1]
    basic_tokens = [attrs for tag, attrs in NamedElements(setup_basic).elements if attrs["name"] == "csrfmiddlewaretoken"]
    assert len(basic_tokens) == 1
    assert basic_tokens[0]["type"] == "hidden"
    assert basic_tokens[0]["value"]
    assert {attrs["name"] for _, attrs in NamedElements(advanced).elements} == {
        "folder",
        "name",
        "limit",
        "tags",
        "schedule",
        "setting_IMPORTERS_BROWSER_ACCOUNT",
        "setting_IMPORTERS_BROWSER_URL",
    }
    images = re.findall(r'<img src="([^"]+)"', html.split('<aside class="setup-guide">', 1)[1])
    assert len(images) >= 2
    for url in images:
        response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert b"".join(response.streaming_content).startswith(b"\x89PNG")


def test_prefer_previous_importer_machine_for_one_poll(admin_client, import_site):
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer
    from django_compact_uuid import uuid7

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"setting_IMPORTER_RSS_URL": f"{url}/feed.xml"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    preview = f"/admin/importers/{source.pk}/preview/"
    assert admin_client.post(preview, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    first = source.runs.get()
    assert first.status == "succeeded" and first.items
    assert admin_client.post(preview, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    peer_id = uuid7()
    assert not run_next_importer(daemon_machine_id=peer_id)
    assert run_next_importer(daemon_machine_id=first.owner.machine_id)
    assert source.runs.filter(status="succeeded").count() == 2
    assert admin_client.post(preview, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    # If the preferred worker is down, the next poll can claim the same row.
    assert source.runs.filter(status="queued").update(created_at=timezone.now() - timedelta(minutes=1)) == 1
    assert run_next_importer(daemon_machine_id=peer_id)
    assert source.runs.filter(status="succeeded").count() == 3


def test_importer_minimal_setup_uses_defaults(admin_client, import_site):
    from archivebox.importers.models import ImporterSource

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {
            "setting_IMPORTER_RSS_URL": f"{url}/feed.xml",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    assert source.name == "RSS & Atom · Feed articles"
    assert source.limit == 100
    assert source.schedule == ""
    assert source.settings == {"IMPORTER_RSS_URL": f"{url}/feed.xml"}


@pytest.mark.parametrize("category", ["Technology", "X" * 101, "First\u2028Second\u2029Third"])
def test_real_feed_categories_reach_only_their_snapshot(admin_client, import_site, category):
    import json
    from html import escape

    from archivebox.core.models import Tag
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer
    from archivebox.workers.runner import run_crawl

    root, url = import_site
    (root / "untagged.html").write_text("<html><title>Untagged article</title><body>Other content.</body></html>")
    (root / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Categories</title><item><guid>one</guid>'
        f"<link>{url}/article.html</link><category>Science &amp; Society</category><category>{escape(category)}</category>"
        f"</item><item><guid>two</guid><link>{url}/untagged.html</link></item></channel></rss>",
    )
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Categories", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "tags": "Manual source tag"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Categories")
    assert source.settings == {"IMPORTER_RSS_URL": f"{url}/feed.xml"}
    assert admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    run = source.runs.get()
    assert run.status == "succeeded", run.message
    assert run.crawl_id
    assert run.items[0]["metadata"].get("tags", []) == ["Science & Society", category], run.items
    source.refresh_from_db()
    assert source.checkpoint
    lines = run.crawl.urls.splitlines()
    assert len(lines) == 2, lines
    assert json.loads(lines[0])["tags"] == ["Science & Society", category[:100]]
    run_crawl(str(run.crawl_id), selected_plugins=["title", "wget"])
    snapshots = list(run.crawl.snapshot_set.all())
    assert len(snapshots) == 2
    tags = {snapshot.url: set(snapshot.tags.values_list("name", flat=True)) for snapshot in snapshots}
    assert tags[f"{url}/article.html"] == {"Science & Society", category[:100], "Manual source tag"}
    assert tags[f"{url}/untagged.html"] == {"Manual source tag"}
    for snapshot in snapshots:
        assert snapshot.archiveresult_set.filter(plugin="wget", status="succeeded").exists()
    science_tag = Tag.objects.get(name="Science & Society")
    page = admin_client.get(f"/admin/core/tag/{science_tag.pk}/change/", HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    assert b"Science &amp; Society" in page.content
    assert b"Science &amp;amp; Society" not in page.content


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_imported_url_line_separators_do_not_create_crawl_lines(admin_client, import_site, separator):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    (root / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Invalid link</title>'
        f"<item><guid>one</guid><link>{url}/article.html{separator}https://injected.example/</link></item></channel></rss>",
    )
    assert (
        admin_client.post(
            "/admin/importers/new/importer_rss/feed/",
            {"name": "Invalid link", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml"},
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 302
    )
    source = ImporterSource.objects.get(name="Invalid link")
    assert admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    run = source.runs.get()
    assert run.status == "failed", run.message
    assert "single line" in run.message
    assert run.crawl_id is None
    source.refresh_from_db()
    assert source.checkpoint == {}


@pytest.mark.parametrize(
    "value,expected",
    [
        ('Science <img src=x onerror="alert(1)"> &amp; Society', "Science  & Society"),
        ("1 &lt; 2 &amp; 3 &gt; 2", "1 < 2 & 3 > 2"),
    ],
)
def test_tag_text_is_decoded_once_and_rendered_safely(admin_client, value, expected):
    from html import escape

    from archivebox.core.models import Tag
    from archivebox.crawls.models import Crawl

    parsed = Crawl.parse_tag_names([value])[0]
    assert parsed == expected
    assert Crawl.parse_tag_names([parsed]) == [expected]
    tag = Tag.objects.create(name=parsed)
    tag.refresh_from_db()
    assert tag.name == expected
    tag.save()
    tag.refresh_from_db()
    assert tag.name == expected
    response = admin_client.get(f"/admin/core/tag/{tag.pk}/change/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert escape(expected).encode() in response.content
    assert escape(escape(expected)).encode() not in response.content
    assert b'onerror="alert(1)"' not in response.content


@pytest.mark.parametrize("kind", ["rss", "atom"])
def test_normal_feed_crawl_preserves_per_article_tags(initialized_archive, import_site, kind):
    import json

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.tests.conftest import run_archivebox_cmd
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    root, url = import_site
    if kind == "rss":
        feed = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Categories</title><item><guid>one</guid>'
            f"<link>{url}/article.html</link><category>Science &amp; Society</category>"
            "<category>Technology</category></item><item><guid>two</guid>"
            f"<link>{url}/untagged.html</link></item></channel></rss>"
        )
    else:
        feed = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Categories</title><entry><id>one</id>'
            f'<link href="{url}/article.html"/><category term="Science &amp; Society"/>'
            '<category term="Technology"/></entry><entry><id>two</id>'
            f'<link href="{url}/untagged.html"/></entry></feed>'
        )
    (root / "feed.xml").write_text(feed)
    (root / "untagged.html").write_text("<html><title>Untagged article</title><body>Another article.</body></html>")
    result = run_archivebox_cmd(
        ["add", "--depth=1", "--parser=url_list", "--plugins=parse_rss_urls", "--tag=Manual source tag", f"{url}/feed.xml"],
        cwd=initialized_archive,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(initialized_archive):
        snapshots = list(Snapshot.objects.order_by("depth", "url"))
        assert len(snapshots) == 3
        tags = {snapshot.url: set(snapshot.tags.values_list("name", flat=True)) for snapshot in snapshots}
        assert tags[f"{url}/feed.xml"] == {"Science & Society", "Technology", "Manual source tag"}
        assert tags[f"{url}/article.html"] == {"Science & Society", "Technology", "Manual source tag"}
        assert tags[f"{url}/untagged.html"] == {"Manual source tag"}
        captured_feed = next(snapshot for snapshot in snapshots if snapshot.depth == 0)
        result = captured_feed.archiveresult_set.get(plugin="parse_rss_urls")
        assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
        records = [json.loads(line) for line in result.process.stdout.splitlines() if line.startswith("{")]
        assert {record["name"] for record in records if record["type"] == "Tag"} == {"Science & Society", "Technology"}
        discovered = {record["url"]: record for record in records if record["type"] == "Snapshot"}
        assert set(discovered) == {f"{url}/article.html", f"{url}/untagged.html"}
        assert discovered[f"{url}/article.html"]["tags"] == "Science & Society,Technology"
        assert "tags" not in discovered[f"{url}/untagged.html"]


def test_browser_importer_discovers_account_from_selected_persona(admin_client):
    from archivebox.importers.models import ImporterSource
    from archivebox.personas.models import Persona

    persona = Persona.get_or_create_named("Importers browser setup")
    path = "/admin/importers/new/importers_browser/reddit_saves/"
    response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
    assert [field.name for field in response.context["form"].basic_fields] == ["persona"]
    response = admin_client.post(path, {"persona": persona.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    assert source.persona == persona
    assert source.settings["IMPORTERS_BROWSER_ACCOUNT"] == ""
    assert source.account == {}
    assert source.checkpoint == {}


@pytest.mark.parametrize("action", ["check", "preview", "import"])
@pytest.mark.parametrize("checkpoint", [{}, {"cursor": "saved-progress"}])
def test_browser_request_carries_existing_account_pin(admin_client, action, checkpoint):
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.personas.models import Persona

    persona = Persona.get_or_create_named("Importer account context")
    response = admin_client.post(
        "/admin/importers/new/importers_browser/reddit_saves/",
        {"persona": persona.pk},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    # A real persisted source pin is the enqueue input, not an authentication
    # simulation. This test exercises request construction, not browser access.
    source.account = {"id": "opaque:ExactCase", "label": "Prior detected account"}
    source.checkpoint = checkpoint
    source.save(update_fields=["account", "checkpoint"])

    response = admin_client.post(f"/admin/importers/{source.pk}/{action}/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    run = source.runs.get()
    assert run.request["expected_account"] == source.account
    assert run.action == run.request["action"] == ("import" if action == "import" else "preview")
    assert run.request["checkpoint"] == (source.checkpoint if action == "import" else {})
    source.refresh_from_db()
    assert source.account["id"] == "opaque:ExactCase"
    assert source.checkpoint == checkpoint
    assert run.status == "queued" and run.crawl_id is None and Crawl.objects.count() == 0


def test_custom_importer_requires_post_and_csrf(admin_client, admin_user):
    from django.test import Client

    assert admin_client.get("/admin/importers/custom/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user)
    assert client.post("/admin/importers/custom/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 403


def test_import_all_drains_every_batch_and_skips_existing_items(admin_client, import_site):
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    root, url = import_site
    (root / "links.csv").write_text("URL,Title\n" + "\n".join(f"{url}/article-{i}.html,Article {i}" for i in range(7)))
    response = admin_client.post(
        "/admin/importers/new/importer_sheets/rows/",
        {"setting_IMPORTER_SHEETS_URL": f"{url}/links.csv", "setting_IMPORTER_SHEETS_COLUMN": "URL", "limit": 2},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get()
    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    for _ in range(4):
        assert run_next_importer()
    assert not run_next_importer()
    runs = list(source.runs.order_by("created_at"))
    assert [len(run.items) for run in runs] == [2, 2, 2, 1]
    assert all(run.status == "succeeded" and run.crawl_id for run in runs)
    assert len({item["id"] for run in runs for item in run.items}) == 7
    assert [run.result["has_more"] for run in runs] == [True, True, True, False]
    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    assert source.runs.first().items == []
    (root / "links.csv").write_text((root / "links.csv").read_text() + f"\n{url}/added.html,New addition\n")
    admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    assert [item["url"] for item in source.runs.first().items] == [f"{url}/added.html"]


def test_every_declared_importer_setup_renders_with_available_images(admin_client):
    from archivebox.importers.catalog import get_importers

    definitions = get_importers()
    assert len(definitions) >= 20
    for definition in definitions.values():
        response = admin_client.get(f"/admin/importers/new/{definition.plugin}/{definition.feed}/", HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, (definition.plugin, definition.feed)
        if definition.auth == "persona":
            assert {field.name for field in response.context["form"].basic_fields} == {"persona"}
            assert not response.context["form"].fields["setting_IMPORTERS_BROWSER_ACCOUNT"].required
        for step, guide in enumerate(definition.setup):
            if guide.get("image"):
                response = admin_client.get(
                    f"/admin/importers/guide/{definition.plugin}/{definition.feed}/{step}/",
                    HTTP_HOST=ADMIN_TEST_HOST,
                )
                assert response.status_code == 200, (definition.plugin, definition.feed, step)
                assert response["Content-Type"].startswith("image/")
                assert b"".join(response.streaming_content)


def test_malformed_importer_ids_are_not_server_errors(admin_client):
    for suffix in ("", "edit/", "import/"):
        path = f"/admin/importers/{'-' * 32}/{suffix}"
        assert admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


def test_reset_learned_code_uses_worker_and_preserves_progress(admin_client, import_site):
    from archivebox.config.constants import CONSTANTS
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Reset code", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Reset code")
    admin_client.post(f"{source.get_absolute_url()}import/", HTTP_HOST=ADMIN_TEST_HOST)
    assert run_next_importer()
    source.refresh_from_db()
    checkpoint = source.checkpoint
    imported = source.runs.get()
    assert imported.status == "succeeded", imported.message
    assert imported.crawl_id
    root = CONSTANTS.DATA_DIR / "importers" / str(source.pk)
    state = root / "state"
    (state / "harness").mkdir(parents=True)
    (state / "harness" / "notes.txt").write_text("Local notes to reset")
    # A user's independent version control and run history must survive reset.
    import subprocess

    subprocess.run(["git", "init", "--quiet", str(state)], check=True)
    history = root / str(imported.pk) / "harness.log"
    history.write_text("Previous run log")
    html = admin_client.get(source.get_absolute_url(), HTTP_HOST=ADMIN_TEST_HOST).content.decode()
    assert str(state) in html
    assert "Reset learned code" in html
    assert "version control" in html

    endpoint = f"{source.get_absolute_url()}reset_code/"
    response = admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    reset = source.runs.get(action="reset_code")
    assert reset.status == "queued"
    assert (state / "harness" / "notes.txt").exists()
    # A second action cannot start while the reset owns this source.
    admin_client.post(f"{source.get_absolute_url()}preview/", HTTP_HOST=ADMIN_TEST_HOST)
    assert source.runs.filter(status="queued").count() == 1
    assert run_next_importer()
    reset.refresh_from_db()
    source.refresh_from_db()
    assert reset.status == "succeeded", reset.message
    assert not (state / "harness").exists()
    assert (state / ".git" / "HEAD").is_file()
    assert history.read_text() == "Previous run log"
    assert source.checkpoint == checkpoint
    assert source.runs.get(pk=imported.pk).crawl_id == imported.crawl_id
    assert reset.crawl_id is None


def test_run_activity_links_recorded_sessions_and_protects_logs(admin_client, import_site, tmp_path):
    import json
    from pathlib import Path
    from django.test import Client
    from django.urls import reverse
    from archivebox.importers.diagnostics import run_directory
    from archivebox.importers.models import ImporterSource

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Run activity", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Run activity")
    admin_client.post(f"{source.get_absolute_url()}check/", HTTP_HOST=ADMIN_TEST_HOST)
    run = source.runs.get()
    directory = run_directory(run)
    directory.mkdir(parents=True)
    events = json.loads((Path(__file__).parent / "fixtures/importers/opencode_sessions.json").read_text())
    for name, event in events.items():
        (directory / name).write_text(json.dumps(event) + "\n")
    # Real PNG bytes exercise private artifact serving independently of the
    # browser plugin's live capture test.
    screenshot = (Path(__file__).parents[1] / "templates/static/chrome_extension_icon.png").read_bytes()
    (directory / "failure-1.png").write_bytes(screenshot)
    screenshot_url = f"/admin/importers/runs/{run.pk}/screenshots/failure-1.png"
    for endpoint in (reverse("importers:source-activity", args=[source.pk]), reverse("importers:run-activity", args=[run.pk])):
        response = admin_client.get(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert response.json()["active"] is True
        for event in events.values():
            assert f"/admin/agent/?session={event['sessionID']}" in response.json()["html"]
        assert f'src="{screenshot_url}"' in response.json()["html"]
        assert "Failure screen" in response.json()["html"]
        assert Client().get(endpoint, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    response = admin_client.get(screenshot_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response["Content-Type"] == "image/png"
    assert "no-store" in response["Cache-Control"]
    assert b"".join(response.streaming_content) == screenshot
    assert Client().get(screenshot_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    name = "learning-1.jsonl"
    endpoint = reverse("importers:run-log", args=[run.pk, name])
    response = admin_client.get(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == (directory / name).read_bytes()
    assert Client().get(endpoint, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    private = tmp_path / "not-a-run-log"
    private.write_text("Not served")
    (directory / "failure.log").symlink_to(private)
    (directory / "failure-2.png").symlink_to(private)
    for name in ("failure-2.png", "request.json", "failure-99.png", "../request.json"):
        assert admin_client.get(f"/admin/importers/runs/{run.pk}/screenshots/{name}", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    for name in ("failure.log", "request.json"):
        assert admin_client.get(reverse("importers:run-log", args=[run.pk, name]), HTTP_HOST=ADMIN_TEST_HOST).status_code == 404


def test_importer_navigation_table_and_paginated_history(admin_client, import_site):
    from django.urls import reverse
    from lxml.html import fromstring

    from archivebox.core.models import Folder, Tag
    from archivebox.importers.models import ImporterSource
    from archivebox.personas.models import Persona

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "History", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="History")
    folder = Folder.objects.create(name="📚 Reading", created_by=source.created_by)
    persona = Persona.get_or_create_named("Reading profile")
    tag = Tag.objects.create(name="reading")
    source.folder, source.persona, source.tags = folder, persona, "reading,unsaved"
    source.save(update_fields=["folder", "persona", "tags"])
    for _ in range(21):
        assert admin_client.post(f"{source.get_absolute_url()}check/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
        assert admin_client.post(f"{source.get_absolute_url()}pause/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    admin_client.post(f"{source.get_absolute_url()}check/", HTTP_HOST=ADMIN_TEST_HOST)
    document = fromstring(admin_client.get(source.get_absolute_url(), HTTP_HOST=ADMIN_TEST_HOST).content.decode())
    table = document.get_element_by_id("result_list")
    assert len(table.xpath("./tbody/tr")) == 20
    run_ids = source.runs.order_by("-created_at", "-id").values_list("pk", flat=True)[:20]
    displayed_ids = [link.text_content().rsplit(" · ", 1)[1] for link in table.xpath("./tbody/tr/td[1]/a")]
    assert displayed_ids == [str(run_id)[-8:] for run_id in run_ids]
    assert table.xpath(".//thead//a[contains(@href, '?o=')]")
    assert document.xpath("//a[normalize-space()='Edit settings']/../form/button[normalize-space()='Dry Run']")
    persona_url = reverse("admin:personas_persona_change", args=[persona.pk])
    assert document.xpath(f"//main//span[@class='tag-pill']/a[@href='{persona_url}']/text()") == ["Reading profile"]
    assert not document.xpath(f"//main//a[starts-with(@href, '{persona_url}#')]")
    assert document.xpath(f"//main//span[@class='tag-pill']/a[contains(@href, 'folder={folder.pk}')]/text()") == ["📚 Reading"]
    assert document.xpath("//dt[normalize-space()='Persona']/svg/use[contains(@href, '#user')]")
    assert document.xpath("//dt[normalize-space()='Folder']/svg/use[contains(@href, '#folder')]")
    assert document.xpath(
        f"//span[@data-tag='reading' and contains(@style, '--tag-bg')]/a[contains(@href, 'tags__id__exact={tag.pk}')]/text()",
    ) == ["reading"]
    assert document.xpath("//span[@data-tag='unsaved']/text()") == ["unsaved"]
    second_page = document.xpath("//nav[@class='paginator']//a[normalize-space()='2']/@href")[0]
    response = admin_client.get(f"{source.get_absolute_url()}activity/{second_page}", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.json()["active"] is True  # Active run may be on another page.
    assert response.json()["html"].split("<tbody>")[1].split("</tbody>")[0].count("<tr>") == 2
    html = admin_client.get("/admin/importers/", HTTP_HOST=ADMIN_TEST_HOST).content.decode()
    assert f'href="{source.get_absolute_url()}"' in html.split("<tbody>")[1].split("</tbody>")[0]


def test_admin_dashboard_groups_capture_and_management_cards(admin_client):
    from django.urls import reverse
    from lxml.html import fromstring
    from archivebox.core.templatetags.core_tags import plugin_ui
    from archivebox.machine.models import Machine

    # Server pages read the identity that the CLI registers during collection startup.
    Machine.current()
    home = admin_client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST)
    assert home.status_code == 200
    dashboard = fromstring(home.content)
    capture_rows = dashboard.find_class("abx-admin-flow__row")

    def links(row):
        return [anchor.get("href") for anchor in row.find_class("abx-admin-card__main--link")]

    assert links(capture_rows[0]) == ["/admin/crawls/crawl/", "/admin/crawls/crawlschedule/", "/admin/importers/"]
    assert links(capture_rows[1]) == ["/admin/core/snapshot/", "/admin/domains/", "/admin/core/tag/"]
    assert links(capture_rows[2])[0] == "/admin/core/archiveresult/"
    titles = {
        " ".join(anchor.find_class("abx-admin-card__title")[0].text_content().split()): anchor.get("href")
        for anchor in dashboard.find_class("abx-admin-card__main--link")
    }

    def section(name):
        return dashboard.xpath(f"//section[@aria-labelledby='abx-admin-{name}-title']")[0]

    assert links(section("configuration")) == [
        "/admin/personas/persona/",
        "/admin/rules/",
        "/admin/auth/user/",
        "/admin/environment/config/",
    ]
    assert links(section("api")) == [
        "/admin/api/apitoken/",
        "/admin/rules/?filter=http",
    ]
    api_url = section("api").xpath(".//header/a")[0]
    assert api_url.text_content().strip() == api_url.get("href") == "http://api.archivebox.localhost:5797/api/v1/"
    get_key = section("api").xpath('.//a[normalize-space()="Get Key"]')[0]
    assert get_key.get("href") == reverse("admin:api_apitoken_add")
    assert admin_client.get(get_key.get("href"), HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert titles["Personas & Configs"] == "/admin/personas/persona/"
    assert titles["Rules Engine"] == "/admin/rules/"
    assert titles["Webhooks"] == "/admin/rules/?filter=http"
    assert titles["API Keys"] == "/admin/api/apitoken/"
    assert titles["Admin Users"] == "/admin/auth/user/"
    assert titles["Admin Configuration"] == "/admin/environment/config/"
    assert titles["Servers"] == "/admin/machine/machine/"
    server = section("server")
    api, machines, storage, network = server.find_class("abx-admin-split")
    assert links(api) == [titles["API Keys"], titles["Webhooks"]]

    # Compare against the actual installed providers so an optional card cannot
    # silently disappear, move to another pair or be duplicated by the host.
    def slot_links(slot):
        return links(fromstring(f"<div>{plugin_ui(home.context[0], slot)}</div>"))

    assert links(machines) == [titles["Servers"], *slot_links("admin_machine_cards")]
    assert links(storage) == [*slot_links("admin_storage_cards"), "/admin/storage/setup/"]
    assert links(network) == [*slot_links("admin_network_cards"), "/admin/machine/networkinterface/"]
    assert len(links(server)) == len(set(links(server)))
    for url in links(machines)[1:]:
        assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert links(server) == [
        *links(section("api")),
        *links(machines),
        *links(storage),
        *links(network),
        *slot_links("admin_environment_cards"),
    ]
    assert links(section("debugging")) == [
        "/admin/environment/binaries/",
        "/admin/environment/plugins/",
        "/admin/environment/workers/",
        "/admin/environment/logs/",
    ]
    assert links(section("provenance")) == [
        "/admin/machine/process/",
        "/admin/machine/binary/",
    ]
    for title in ("Importers", "Domains", "Personas & Configs", "Webhooks", "Rules Engine", "Servers", "Network Interfaces"):
        assert admin_client.get(titles[title], HTTP_HOST=ADMIN_TEST_HOST).status_code == 200


@pytest.mark.parametrize("status", ["queued", "running", "succeeded", "failed", "needs_login", "cancelled"])
def test_run_without_message_displays_its_lifecycle(admin_client, import_site, status):
    from django.urls import reverse
    from django.utils import timezone
    from archivebox.importers.models import ImporterSource

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Lifecycle status", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": "50"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Lifecycle status")
    assert admin_client.post(f"{source.get_absolute_url()}check/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    run = source.runs.get()
    run.status = status
    # Cancelled queued work can finish without ever starting.
    run.started_at = timezone.now() if status not in ("queued", "cancelled") else None
    run.finished_at = timezone.now() if status not in ("queued", "running") else None
    run.save()
    paths = [source.get_absolute_url(), reverse("importers:run", args=[run.pk])]
    endpoints = [reverse("importers:source-activity", args=[source.pk]), reverse("importers:run-activity", args=[run.pk])]
    for endpoint in paths + endpoints:
        response = admin_client.get(endpoint, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        html = response.json()["html"] if endpoint in endpoints else response.content.decode()
        if status == "queued":
            assert "Waiting for the ArchiveBox worker." in html
        else:
            assert "Waiting for the ArchiveBox worker." not in html
            assert ">Waiting for worker" not in html
        if status == "running":
            assert "Importer is running. No activity update yet." in html
        if status == "cancelled":
            assert "Not started" in html


def test_worker_stop_preserves_pending_page_and_restarts_from_last_committed_page(admin_client, httpserver):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections
    from werkzeug import Response

    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import run_next_importer

    url = httpserver.url_for("/reading.xml")
    feed = (
        "<rss version='2.0'><channel><title>Reading list</title>"
        + "".join(f"<item><guid>page-{i}</guid><title>Page {i}</title><link>{url}/{i}</link></item>" for i in range(3))
        + "</channel></rss>"
    )
    waiting, release, stop = Event(), Event(), Event()

    def blocked_feed(_request):
        waiting.set()
        release.wait()
        return Response(feed, content_type="application/rss+xml")

    httpserver.expect_ordered_request("/reading.xml").respond_with_data(feed, content_type="application/rss+xml")
    httpserver.expect_ordered_request("/reading.xml").respond_with_handler(blocked_feed)
    httpserver.expect_request("/reading.xml").respond_with_data(feed, content_type="application/rss+xml")

    assert (
        admin_client.post(
            "/admin/importers/new/importer_rss/feed/",
            {"name": "Paginated feed", "setting_IMPORTER_RSS_URL": url, "limit": 1, "schedule": "daily"},
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 302
    )
    source = ImporterSource.objects.get(name="Paginated feed")
    import_url = f"/admin/importers/{source.pk}/import/"
    assert admin_client.post(import_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    source.refresh_from_db()
    checkpoint = source.checkpoint
    next_run_at = source.next_run_at
    assert source.enabled and next_run_at is not None
    first, next_page = source.runs.order_by("created_at")
    assert first.status == "succeeded"
    assert [item["url"] for item in first.items] == [f"{url}/0"]
    assert next_page.request["checkpoint"] == checkpoint

    def run():
        try:
            return run_next_importer(stop)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        try:
            assert waiting.wait(20), "Importer did not request the continuation feed"
            stop.set()
            assert future.result(timeout=20)
        finally:
            release.set()

    next_page.refresh_from_db()
    source.refresh_from_db()
    assert not next_page.cancel_requested
    assert next_page.status == "failed"
    assert "worker stopped" in next_page.message
    assert next_page.crawl_id is None
    assert source.checkpoint == checkpoint
    assert source.enabled and source.next_run_at == next_run_at
    assert Crawl.objects.count() == 1

    assert admin_client.post(import_url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    assert run_next_importer()
    assert not run_next_importer()
    delivered = [item["url"] for run in source.runs.order_by("created_at") for item in run.items]
    assert delivered == [f"{url}/{i}" for i in range(3)]
    assert Crawl.objects.count() == 3
    source.refresh_from_db()
    assert source.enabled and source.next_run_at == next_run_at


def test_importer_recovery_reads_only_owner_liveness_fields(admin_client, import_site):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.importers.models import ImporterRun, ImporterSource
    from archivebox.importers.service import recover_interrupted
    from archivebox.machine.models import Process

    _, url = import_site
    response = admin_client.post(
        "/admin/importers/new/importer_rss/feed/",
        {"name": "Owner recovery", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    source = ImporterSource.objects.get(name="Owner recovery")
    owner = Process.current()
    run = ImporterRun.objects.create(source=source, status=ImporterRun.Status.RUNNING, owner=owner)
    with CaptureQueriesContext(connection) as queries:
        recover_interrupted()
    run.refresh_from_db()
    assert run.status == ImporterRun.Status.RUNNING
    recovery_reads = [row["sql"] for row in queries if 'FROM "importers_importerrun"' in row["sql"]]
    assert len(recovery_reads) == 1, recovery_reads
    projection = recovery_reads[0].split(" FROM ", 1)[0]
    for field in ("request", "items", "result", "stdout", "stderr"):
        assert f'."{field}"' not in projection, projection
    assert not any('FROM "machine_process"' in row["sql"] for row in queries), queries.captured_queries


@pytest.mark.parametrize("paused", [True, False])
def test_worker_recovery_preserves_explicit_pause(admin_client, import_site, paused):
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterRun, ImporterSource
    from archivebox.importers.service import recover_interrupted, run_next_importer

    root, url = import_site
    (root / "feed.xml").write_text(
        "<rss version='2.0'><channel><title>Feed</title>"
        + "".join(f"<item><guid>{i}</guid><title>Page {i}</title><link>{url}/{i}</link></item>" for i in range(2))
        + "</channel></rss>",
    )
    assert (
        admin_client.post(
            "/admin/importers/new/importer_rss/feed/",
            {"name": "Interrupted feed", "setting_IMPORTER_RSS_URL": f"{url}/feed.xml", "limit": 1, "schedule": "daily"},
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 302
    )
    source = ImporterSource.objects.get(name="Interrupted feed")
    assert admin_client.post(f"/admin/importers/{source.pk}/import/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert run_next_importer()
    source.refresh_from_db()
    checkpoint, next_run_at = source.checkpoint, source.next_run_at
    assert checkpoint and source.enabled and next_run_at is not None

    first, continuation = source.runs.order_by("created_at")
    assert first.status == ImporterRun.Status.SUCCEEDED
    assert continuation.status == ImporterRun.Status.QUEUED
    assert continuation.request["checkpoint"] == checkpoint
    # Recovery does not discard a continuation that was not claimed yet.
    recover_interrupted()
    continuation.refresh_from_db()
    assert continuation.status == ImporterRun.Status.QUEUED
    # Durable recovery input: the owner of an already-claimed run is gone.
    ImporterRun.objects.filter(pk=continuation.pk).update(status=ImporterRun.Status.RUNNING, owner=None)
    if paused:
        assert admin_client.post(f"/admin/importers/{source.pk}/pause/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    recover_interrupted()

    continuation.refresh_from_db()
    source.refresh_from_db()
    assert continuation.status == (ImporterRun.Status.CANCELLED if paused else ImporterRun.Status.FAILED)
    assert ("cancelled" if paused else "worker stopped") in continuation.message.lower()
    assert continuation.cancel_requested == paused
    assert continuation.finished_at is not None
    assert not continuation.items and continuation.crawl_id is None
    assert source.checkpoint == checkpoint
    assert source.enabled == (not paused)
    assert source.next_run_at == (None if paused else next_run_at)
    assert source.runs.count() == 2 and Crawl.objects.count() == 1
    assert not run_next_importer()
