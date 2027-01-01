# ruff: noqa: F811 - pytest injects the imported shared capture fixture by name.
"""Portable site exports from real captured pages through the native command."""

from archivebox.tests import require, user_manager
import json

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from archivebox.tests.conftest import ADMIN_TEST_HOST
from archivebox.tests.test_original_domain import saved_site  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def test_domains_use_shared_portable_export_links(admin_client, saved_site):
    page = admin_client.get("/admin/domains/", {"table": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    for format in ("html_zip", "wacz"):
        assert f'data-export-format="{format}" role="menuitem"'.encode() in page.content
        assert f'href="/admin/core/snapshot/export.{format}?'.encode() in page.content


@pytest.mark.parametrize("format", ["html", "html_zip", "wacz"])
def test_domain_export_rejects_relative_server_directory(admin_client, saved_site, format):
    from archivebox.machine.models import Process

    response = admin_client.post(
        f"/admin/core/snapshot/export.{format}",
        {"directory": "relative/path"},
        query_params={"domain": "*.ycombinator.com"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 400
    assert not Process.objects.filter(worker_type="site-export").exists()
    assert b"absolute server directory" in response.content


def test_static_site_command_preserves_sources_and_exports_links(saved_site, tmp_path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import ArchiveResult

    newest, _, body = saved_site[1]
    mirror = newest.output_dir / "wget/news.ycombinator.com/newest.html"
    mirror.parent.mkdir(parents=True)
    mirror.write_bytes(body)
    ArchiveResult.objects.create(snapshot=newest, plugin="wget", status="succeeded", output_str="wget/news.ycombinator.com/newest.html")
    destination = tmp_path / "export"
    with CaptureQueriesContext(connection) as queries:
        call_command("site_export", query="domain=news.ycombinator.com", format="html", destination=str(destination))
    # Every snapshot needs its crawl owner to derive the stored path; the batch
    # query must provide it rather than repeat one full Crawl lookup per page.
    assert not [query["sql"] for query in queries if 'FROM "crawls_crawl"' in query["sql"]]
    manifest = json.loads((destination / "pages.json").read_text())
    assert len(manifest) == len(saved_site)
    paths = {entry["url"]: entry["path"] for entry in manifest}
    assert (destination / "index.html").is_file()
    homepage = destination / paths["https://news.ycombinator.com/"]
    body = homepage.read_text()
    assert "archivebox-links.js" in body
    links = (destination / "archivebox-links.js").read_text()
    assert "newest" in links
    assert f'"//news.ycombinator.com/newest.html": "{paths["https://news.ycombinator.com/newest"]}"' in links
    assert "//news.ycombinator.com/index.html" not in links
    assert b"archivebox-links.js" in (destination / f"pages/{newest.pk}/wget/news.ycombinator.com/newest.html").read_bytes()
    assert "../" in body
    assert "https://news.ycombinator.com/ask" in body
    assert not list(destination.rglob("*.sqlite3"))
    assert not list(destination.rglob("cookies*"))
    for _, source, original in saved_site:
        assert source.read_bytes() == original
    # Repeating a command never overwrites an existing export or original bytes.
    original_export = homepage.read_bytes()
    with pytest.raises(CommandError, match="File exists"):
        call_command("site_export", query="domain=news.ycombinator.com", format="html", destination=str(destination))
    assert homepage.read_bytes() == original_export


def test_site_export_ui_requires_absolute_server_path(admin_client, saved_site):
    crawl = saved_site[0][0].crawl
    crawl.tags_str = "site-clone"
    crawl.save(update_fields=["tags_str"])
    detail = f"/admin/domains/{crawl.pk}/"
    response = admin_client.post(
        "/admin/core/snapshot/export.html",
        {"directory": "relative/path"},
        query_params={"crawl_id": str(crawl.pk)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 400
    assert b"absolute server directory" in response.content
    from archivebox.machine.models import Process

    assert not Process.objects.filter(worker_type="site-export").exists()
    assert admin_client.get(detail + "export/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    page = admin_client.get("/admin/core/snapshot/export.html_zip", {"domain": "example.com"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    assert page["Content-Type"] == "application/json"
    assert page.json() == {"format": "html_zip", "query": "domain=example.com", "count": 0, "jobs": []}


@pytest.mark.parametrize("config", [None, {"TIMEOUT": 127}])
def test_snapshot_setting_uses_machine_config(admin_client, config):
    from django.urls import reverse
    from lxml.html import fromstring
    from archivebox.config.collection import _load_file_config_dict
    from archivebox.config.common import get_config
    from archivebox.machine.models import Machine

    machine = Machine.current()
    # The settings editor must merge the change into the latest persisted
    # values even when Machine.current() has already been cached.
    machine.save(update_fields=["config"])
    Machine.objects.filter(pk=machine.pk).update(config=config)
    url = reverse("admin:machine_machine_change", args=[machine.pk])
    for enabled in (True, False):
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        form = fromstring(page.content).get_element_by_id("machine_form")
        fields = dict(form.form_values())
        # The key-value widget fills the hidden JSON input on submit.
        fields["config"] = json.dumps(page.context["adminform"].form.initial["config"] or {})
        fields.update(
            settings_editor="1",
            settings_changed="REWRITE_ARCHIVED_LINKS",
            plugin_config__archivebox__REWRITE_ARCHIVED_LINKS=str(enabled).lower(),
        )
        response = admin_client.post(url, fields, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 302, response.context["adminform"].form.errors
        machine.refresh_from_db()
        # The editor removes overrides when the user selects the default.
        expected = {"REWRITE_ARCHIVED_LINKS": True} if enabled else {}
        assert machine.config == {**(config or {}), **expected}
        file_config, _mtime = _load_file_config_dict()
        assert file_config.get("REWRITE_ARCHIVED_LINKS") == ("True" if enabled else None)
        assert get_config().REWRITE_ARCHIVED_LINKS is enabled


def test_static_zip_export_and_size_limit_use_saved_pages(saved_site, tmp_path):
    import zipfile

    metadata = saved_site[0][1].parent / ".DS_Store"
    metadata.touch()
    destination = tmp_path / "zip-export"
    call_command("site_export", query="domain=news.ycombinator.com", format="html_zip", destination=str(destination), max_bytes=4 * 1024**3)
    assert [item.name for item in destination.iterdir()] == ["site.zip"]
    with zipfile.ZipFile(destination / "site.zip") as archive:
        assert metadata.exists()
        assert all(name.split("/")[-1] != ".DS_Store" for name in archive.namelist())
        assert "index.html" in archive.namelist()
        manifest = json.loads(archive.read("pages.json"))
        assert len(manifest) == len(saved_site)
        assert b"archivebox-links.js" in archive.read(manifest[0]["path"])
        assert b"newest" in archive.read("archivebox-links.js")
    with pytest.raises(CommandError, match="exceeds"):
        call_command(
            "site_export",
            query="domain=news.ycombinator.com",
            format="html_zip",
            destination=str(tmp_path / "limited"),
            max_bytes=100,
        )
    assert not (tmp_path / "limited").exists()
    for _, source, original in saved_site:
        assert source.read_bytes() == original


def test_static_export_preserves_non_utf8_capture_bytes(saved_site, tmp_path):
    snapshot, source, _original = saved_site[0]
    # A saved page's declared charset and bytes must survive URL rewriting.
    body = (
        b'<!doctype html><html><head><meta charset="windows-1252"></head><body>Encoded: \xe9 \x97 <a href="/newest">new</a></body></html>'
    )
    source.write_bytes(body)
    destination = tmp_path / "encoded-export"
    call_command("site_export", query="domain=news.ycombinator.com", format="html", destination=str(destination))
    output = destination / "pages" / str(snapshot.pk) / "dom/output.html"
    assert b'charset="windows-1252"' in output.read_bytes()
    assert b"Encoded: \xe9 \x97" in output.read_bytes()
    assert b"archivebox-links.js" in output.read_bytes()
    assert source.read_bytes() == body


@pytest.mark.parametrize("format", ["html_zip", "wacz"])
def test_archive_limit_discovery_across_snapshot_batches(saved_site, tmp_path, format):
    from pathlib import Path
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    first = saved_site[0][0]
    if format == "wacz":
        recording = Path(__file__).parent / "fixtures/memento/iframetest.wacz"
        source = first.output_dir / "archivewebpage/archive.wacz"
        source.parent.mkdir(parents=True)
        source.write_bytes(recording.read_bytes())
        ArchiveResult.objects.create(snapshot=first, plugin="archivewebpage", status="succeeded", output_str="archivewebpage/archive.wacz")
    # HTML stops at the first oversized artifact. WACZ must discover later
    # recordings too, because smaller recordings can still fit the budget.
    for _ in range(100):
        crawl = Crawl.objects.create(urls=first.url, created_by=first.crawl.created_by)
        Snapshot.objects.create(url=first.url, crawl=crawl)
    destination = tmp_path / "bounded-export"
    with CaptureQueriesContext(connection) as queries, pytest.raises(CommandError, match="exceeds"):
        call_command(
            "site_export",
            query="domain=news.ycombinator.com&sort=created_at",
            format=format,
            destination=str(destination),
            max_bytes=100,
        )
    later_batches = [query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"] and "OFFSET 100" in query["sql"]]
    assert bool(later_batches) is (format == "wacz")
    # Joining a crawl's entire input list onto each snapshot can multiply
    # the memory needed for one batch by the size of the full crawl.
    assert not any(f'"{Crawl._meta.db_table}"."urls"' in query["sql"] for query in queries if 'FROM "core_snapshot"' in query["sql"])
    assert not destination.exists()


@pytest.mark.parametrize("cold", [False, True])
def test_wacz_limit_counts_selected_recordings_not_other_saved_files(saved_site, tmp_path, settings, cold):
    from pathlib import Path
    import zipfile

    from archivebox.core.models import ArchiveResult, Snapshot

    snapshot = saved_site[0][0]
    fixtures = Path(__file__).parent / "fixtures"
    selected = fixtures / "memento/iframetest.wacz"
    source = snapshot.output_dir / "archivewebpage/archive.wacz"
    source.parent.mkdir(parents=True)
    source.write_bytes(selected.read_bytes())
    ArchiveResult.objects.create(snapshot=snapshot, plugin="archivewebpage", status="succeeded", output_str="archivewebpage/archive.wacz")
    # Saved output outside the selected successful recorder is not bundled.
    other = snapshot.output_dir / "other-recording/archive.wacz"
    other.parent.mkdir()
    other.write_bytes((fixtures / "responsive-images/google-drive.wacz").read_bytes())
    total_size = sum(path.stat().st_size for path in snapshot.output_dir.rglob("*") if path.is_file())
    Snapshot.objects.filter(pk=snapshot.pk).update(output_size=total_size)
    limit = selected.stat().st_size + 2048
    assert total_size > limit
    if cold:
        from archivebox.config.constants import CONSTANTS
        from archivebox.storage.models import File

        bucket = tmp_path / "bucket"
        settings.STORAGES = {
            **settings.STORAGES,
            "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
        }
        for path in (source, other):
            name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
            File.objects.create(snapshot=snapshot, path=name)
            (bucket / name).parent.mkdir(parents=True)
            path.rename(bucket / name)
    destination = tmp_path / "selected-recording"
    call_command(
        "site_export",
        query=f"id={snapshot.pk}",
        format="wacz",
        destination=str(destination),
        max_bytes=limit,
    )
    assert (destination / "site.wacz").stat().st_size <= limit
    if cold:
        assert source.is_file() and not other.exists()
    with zipfile.ZipFile(destination / "site.wacz") as archive:
        package = json.loads(archive.read("datapackage.json"))
        assert len(package["resources"]) == 1
        assert archive.read(package["resources"][0]["path"]) == selected.read_bytes()


def test_wacz_export_fills_limit_across_accessible_owners(saved_site, admin_user, tmp_path):
    from io import StringIO
    from pathlib import Path
    import zipfile

    from archivebox.core.models import ArchiveResult

    fixtures = Path(__file__).parent / "fixtures"
    small = (fixtures / "memento/iframetest.wacz").read_bytes()
    large = (fixtures / "responsive-images/google-drive.wacz").read_bytes()
    assert len(large) > 2 * len(small) + 4096

    from archivebox.cli.archivebox_crawl import transfer_owner_cmd
    from archivebox.machine.models import Process
    from archivebox.workers.archive_jobs import TRANSFER_WORKER_TYPE

    Process.current()
    owner = user_manager().create_user(username="recording-owner")
    crawl = saved_site[0][0].crawl
    # Ownership and the export paths change together when the worker finishes.
    crawl.created_by = owner
    crawl.save(update_fields=["created_by"])
    job = Process.objects.get(worker_type=TRANSFER_WORKER_TYPE, status="queued")
    transfer_owner_cmd.main(args=[*job.cmd[2:], "--process-id", str(job.pk)], standalone_mode=False)
    crawl.refresh_from_db()
    assert crawl.created_by == owner
    sources = []
    for index, (snapshot, _, _) in enumerate(saved_site):
        snapshot.crawl = crawl
        # The requesting administrator can export another owner's captures.
        assert snapshot.crawl.created_by_id != admin_user.pk
        source = snapshot.output_dir / "archivewebpage/archive.wacz"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(large if index == 1 else small)
        sources.append(source)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="archivewebpage",
            status="succeeded",
            output_str="archivewebpage/archive.wacz",
        )
    limit = 2 * len(small) + 4096
    destination = tmp_path / "capped-wacz"
    stdout = StringIO()
    call_command(
        "site_export",
        query="domain=news.ycombinator.com&sort=created_at",
        user=str(admin_user.pk),
        format="wacz",
        destination=str(destination),
        max_bytes=limit,
        stdout=stdout,
    )
    output = destination / "site.wacz"
    assert 2 * len(small) < output.stat().st_size <= limit
    with zipfile.ZipFile(output) as bundle:
        assert bundle.testzip() is None
        package = json.loads(bundle.read("datapackage.json"))
        assert len(package["resources"]) == 2
        assert [bundle.read(item["path"]) for item in package["resources"]] == [small, small]
    report = json.loads(stdout.getvalue().splitlines()[-1])
    assert report["complete"] is True
    assert report["skipped_recordings"] == 1
    assert [path.read_bytes() for path in sources] == [small, large, small]


@pytest.mark.parametrize("format", ["html_zip", "wacz"])
def test_final_archive_size_limit_removes_oversized_output(crawl, tmp_path, format):
    from pathlib import Path

    from archivebox.core.models import ArchiveResult, Snapshot

    snapshot = Snapshot.objects.create(url="https://example.com/", crawl=crawl)
    if format == "wacz":
        body = (Path(__file__).parent / "fixtures/memento/iframetest.wacz").read_bytes()
        plugin, relative = "archivewebpage", "archivewebpage/archive.wacz"
    else:
        body = b"<!doctype html><title>Saved page</title>" + b"".join(
            f'<link rel="stylesheet" href="style-{index}.css">'.encode() for index in range(10)
        )
        plugin, relative = "dom", "dom/output.html"
    source = snapshot.output_dir / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(body)
    if format == "html_zip":
        for index in range(10):
            (source.parent / f"style-{index}.css").write_bytes(b".a{}")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin=plugin,
        status="succeeded",
        output_str=relative,
        output_files={relative: {"size": len(body)}},
        output_size=len(body),
    )
    # First measure genuine rewritten pages/recordings, then exercise packaging
    # overhead that takes the finished archive beyond that payload budget.
    directory = tmp_path / "baseline"
    call_command("site_export", query="domain=example.com", format="html" if format == "html_zip" else "wacz", destination=str(directory))
    limit = sum(path.stat().st_size for path in (directory / "pages").rglob("*") if path.is_file()) if format == "html_zip" else len(body)
    limited = tmp_path / "limited"
    with pytest.raises(CommandError, match=rf"{limit} bytes"):
        call_command("site_export", query="domain=example.com", format=format, destination=str(limited), max_bytes=limit)
    assert not limited.exists()
    assert source.read_bytes() == body


def test_domain_delete_uses_native_confirmation_then_queues(admin_client, saved_site):
    from archivebox.core.models import Snapshot

    ids = [str(snapshot.pk) for snapshot, _, _ in saved_site]
    endpoint = "/admin/core/snapshot/?domain=*.news.ycombinator.com"
    selection = {"action": "delete_selected", "select_across": "1", "_selected_action": ["*.news.ycombinator.com"]}
    preview = admin_client.post(endpoint, selection, HTTP_HOST=ADMIN_TEST_HOST)
    assert preview.status_code == 200
    assert any(template.name == "admin/core/snapshot/queue_deletion_confirmation.html" for template in preview.templates)
    assert Snapshot.objects.filter(pk__in=ids, status="deleting").count() == 0
    assert all(source.read_bytes() == original for _, source, original in saved_site)
    confirmed = admin_client.post(
        endpoint,
        {**selection, "post": "yes", "selection": preview.context["selection"]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert confirmed.status_code == 302
    assert Snapshot.objects.filter(pk__in=ids, status="deleting").count() == len(ids)
    assert all(source.read_bytes() == original for _, source, original in saved_site)


@pytest.mark.parametrize("format", ["html_zip", "wacz"])
def test_query_export_uses_folder_subtree_and_preserves_sources(saved_site, tmp_path, format):
    from pathlib import Path
    from urllib.parse import urlencode
    import zipfile

    from archivebox.core.models import ArchiveResult, Folder

    folder = Folder.objects.create(name="Reading")
    child = Folder.objects.create(name="Articles", parent=folder)
    unrelated = Folder.objects.create(name="Elsewhere")
    selected = saved_site[:2]
    for index, (snapshot, _source, _body) in enumerate(saved_site):
        snapshot.folder = [folder, child][index] if index < 2 else unrelated
        snapshot.config = {**snapshot.config, "PERMISSIONS": ("private", "unlisted", "public")[index]}
        snapshot.save(update_fields=["folder", "config"])
    recordings = []
    if format == "wacz":
        fixtures = Path(__file__).parent / "fixtures"
        for index, (snapshot, _source, _body) in enumerate(saved_site):
            recording = (fixtures / ("memento/iframetest.wacz" if index != 1 else "responsive-images/google-drive.wacz")).read_bytes()
            relative = "archivewebpage/archive.wacz"
            output = snapshot.output_dir / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(recording)
            ArchiveResult.objects.create(
                snapshot=snapshot,
                plugin="archivewebpage",
                status="succeeded",
                output_str=relative,
                output_files={relative: {"size": len(recording)}},
                output_size=len(recording),
            )
            if index < 2:
                recordings.append(recording)
    destination = tmp_path / "folder-export"
    call_command("site_export", query=urlencode({"folder": str(folder.pk)}), format=format, destination=str(destination))
    with zipfile.ZipFile(destination / ("site.zip" if format == "html_zip" else "site.wacz")) as archive:
        if format == "html_zip":
            manifest = json.loads(archive.read("pages.json"))
            assert {page["url"] for page in manifest} == {snapshot.url for snapshot, _, _ in selected}
        else:
            package = json.loads(archive.read("datapackage.json"))
            assert len(package["resources"]) == 2
            assert {archive.read(resource["path"]) for resource in package["resources"]} == set(recordings)
            assert sorted(path.name for path in destination.iterdir()) == ["site.wacz"]
    for _snapshot, source, original in saved_site:
        assert source.read_bytes() == original
    limited = tmp_path / "limited-folder-export"
    with pytest.raises(CommandError, match="exceeds"):
        call_command("site_export", query=urlencode({"folder": str(folder.pk)}), format=format, destination=str(limited), max_bytes=100)
    assert not limited.exists()


def test_query_export_combines_native_filters_and_public_visibility(saved_site, tmp_path):
    from urllib.parse import urlencode
    import zipfile
    from archivebox.core.models import Folder

    folder = Folder.objects.create(name="Reading")
    child = Folder.objects.create(name="Articles", parent=folder)
    for snapshot, _source, _body in saved_site:
        snapshot.folder = child
        snapshot.save(update_fields=["folder"])
    query = urlencode({"folder": str(folder.pk), "domain": "news.ycombinator.com", "q": "newest", "search_mode": "meta"})
    destination = tmp_path / "filtered"
    call_command("site_export", query=query, public_only=True, format="html_zip", destination=str(destination))
    with zipfile.ZipFile(destination / "site.zip") as archive:
        assert [page["url"] for page in json.loads(archive.read("pages.json"))] == ["https://news.ycombinator.com/newest"]
    snapshot = next(snapshot for snapshot, _, _ in saved_site if snapshot.url.endswith("/newest"))
    snapshot.config = {**snapshot.config, "PERMISSIONS": "private"}
    snapshot.save(update_fields=["config"])
    with pytest.raises(CommandError, match="No snapshots match these filters"):
        call_command("site_export", query=query, public_only=True, format="html_zip", destination=str(tmp_path / "private"))
    assert not (tmp_path / "private/site.zip").exists()


@pytest.fixture
def export_viewer_bundle(cached_abxpkg_lib_dir):
    import os
    from pathlib import Path

    from abx_plugins import get_plugins_dir
    from abx_plugins.plugins.base.testing import install_required_binary_from_config

    # Saved WACZ bytes alone do not provide the offline static asset bundle.
    install_required_binary_from_config(Path(get_plugins_dir()) / "archivewebpage", "archivewebpage", env=dict(os.environ))


def test_archive_job_api_exports_selected_files_and_revokes_public_download(export_viewer_bundle, initialized_archive):
    from pathlib import Path

    from archivebox.tests.conftest import run_python_cwd

    fixture = Path(__file__).parent / "fixtures/original-domain"
    script = """
import os
from pathlib import Path
os.environ["DATA_DIR"] = str(Path.cwd())
import django
django.setup()
import asyncio, gzip, hashlib, io, json, signal, zipfile
import psutil
from urllib.parse import urlencode
from django.contrib.auth import get_user_model
from django.test import AsyncClient, Client
from archivebox.api.models import APIToken
from archivebox.core.models import ArchiveResult, Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process

user = get_user_model().objects.create_superuser(username="export-api", password="export-api")
token = APIToken.objects.create(created_by=user)
crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=user)
root = Folder.objects.create(name="Hacker News", created_by=user)
child = Folder.objects.create(name="Recent", parent=root, created_by=user)
fixture = Path(FIXTURE_PATH)
saved = []
for index, record in enumerate(json.loads((fixture / "captures.json").read_text())):
    body = gzip.decompress((fixture / record["file"]).read_bytes())
    assert hashlib.sha256(body).hexdigest() == record["sha256"]
    snapshot = Snapshot.objects.create(url=record["url"], crawl=crawl, folder=child, config={"PERMISSIONS": ("public", "unlisted", "private")[index]})
    output = snapshot.output_dir / "dom/output.html"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(body)
    ArchiveResult.objects.create(snapshot=snapshot, plugin="dom", hook_name="on_Snapshot__53_dom.js", status="succeeded", output_str="dom/output.html", output_files={"dom/output.html": {"size": len(body), "mimetype": "text/html"}}, output_size=len(body))
    saved.append((snapshot, output, body))
    recording = snapshot.output_dir / "archivewebpage/archive.wacz"
    recording.parent.mkdir(parents=True, exist_ok=True)
    recording.write_bytes((fixture.parent / "memento/iframetest.wacz").read_bytes())
    ArchiveResult.objects.create(snapshot=snapshot, plugin="archivewebpage", status="succeeded", output_str="archivewebpage/archive.wacz")
from archivebox.api.models import Rule
hook = Rule(name="Export exited", ref="archivebox.machine.models.Process", signal="EXITED", actions=[{"type":"python", "code":"import sys; print(sys.stdin.read())"}])
hook.full_clean()
hook.save()
client = Client(HTTP_HOST="api.archivebox.localhost:5797")
headers = {"HTTP_X_ARCHIVEBOX_API_KEY": token.token}
query = urlencode({"folder": str(root.pk)})
# Web exports must stay inside the collection's exports directory, including
# when a valid subdirectory is replaced by a link to a different location.
exports = Path.cwd() / "exports"
exports.mkdir(exist_ok=True)
outside = Path.cwd() / "logs"
(exports / "linked").symlink_to(outside, target_is_directory=True)
for target in (outside, exports / "linked"):
    response = client.post("/api/v1/core/snapshots/export/html_zip", json.dumps({"query": query, "directory": str(target)}), content_type="application/json", **headers)
    assert response.status_code == 400, response.status_code
assert not Process.objects.filter(worker_type="site-export").exists()
response = client.post("/api/v1/core/snapshots/export/html_zip", json.dumps({"query": query, "directory": str(Path.cwd() / "exports")}), content_type="application/json", **headers)
assert response.status_code == 202, response.content
job = response.json()
process = Process.objects.get(pk=job["id"])
assert job["timeout"] == process.timeout == 12 * 60 * 60
assert token.token not in " ".join(process.cmd)
assert "--query" in process.cmd and "--user" in process.cmd
assert process.cmd[process.cmd.index("--max-bytes") + 1] == str(4 * 1024**3)
# Pause the real first exporter while submitting two more jobs through the API.
# Waiting jobs must retain only their DB rows, not idle Python subprocesses.
os.kill(process.pid, signal.SIGSTOP)
try:
    queued = []
    for ahead, export_format in ((1, "html_zip"), (2, "wacz")):
        response = client.post(f"/api/v1/core/snapshots/export/{export_format}", json.dumps({"query": query}), content_type="application/json", **headers)
        assert response.status_code == 202, response.content
        waiting = response.json()
        queued.append(waiting)
        assert waiting["status"] == "queued", waiting
        assert waiting["queued_ahead"] == ahead, waiting
        assert Process.objects.get(pk=waiting["id"]).pid is None
        assert not Path(waiting["result"]["destination"]).exists()
    response = client.post(queued[0]["cancel_url"], **headers)
    assert response.status_code == 200, response.content
    waiting = client.get(queued[1]["status_url"], **headers).json()
    assert waiting["status"] == "queued" and waiting["queued_ahead"] == 1, waiting
    # A directory accepted by the web request can change while another export runs.
    subdir = exports / "pending"
    subdir.mkdir()
    response = client.post("/api/v1/core/snapshots/export/html_zip", json.dumps({"query": query, "directory": str(subdir)}), content_type="application/json", **headers)
    assert response.status_code == 202 and response.json()["status"] == "queued"
    pending = response.json()["id"]
    subdir.rmdir()
    subdir.symlink_to(outside, target_is_directory=True)
finally:
    os.kill(process.pid, signal.SIGCONT)
assert process.wait(timeout=30) == 0, process.stderr_file.read_text()
next_process = Process.objects.get(pk=queued[1]["id"])
assert next_process.wait(timeout=30) == 0, next_process.stderr_file.read_text()
assert Process.objects.get(pk=pending).wait(timeout=30) == 1
assert not (outside / ("site-" + pending)).exists()
with zipfile.ZipFile(Path(queued[1]["result"]["destination"]) / "site.wacz") as bundle:
    assert len(json.loads(bundle.read("datapackage.json"))["resources"]) == 3
    assert bundle.testzip() is None
assert not Path(queued[0]["result"]["destination"]).exists()
deliveries = [json.loads(row.stdout) for row in Process.objects.filter(worker_type="rule", env__ARCHIVEBOX_RULE_ID=str(hook.pk))]
export_events = [row for row in deliveries if row["id"] == str(process.pk)]
assert len(export_events) == 1, export_events
assert export_events[0]["worker_type"] == "site-export" and export_events[0]["exit_code"] == 0
status = client.get(job["status_url"], **headers)
assert status.status_code == 200, status.content
assert status.json()["result"]["complete"] is True
assert Path(status.json()["result"]["destination"]).is_absolute()
assert client.get(job["download_url"]).status_code == 403
response = client.get(job["download_url"], **headers)
assert response.status_code == 200
assert status.json()["filename"].endswith(".zip") and "-part-" not in status.json()["filename"]
assert status.json()["filename"] in response["Content-Disposition"]
with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as bundle:
    pages = json.loads(bundle.read("pages.json"))
    assert {page["url"] for page in pages} == {snapshot.url for snapshot, _, _ in saved}
    assert b"archivebox-links.js" in bundle.read(pages[0]["path"])
response.close()
# The same native export download must stream under ASGI without Django's
# synchronous-iterator adaptation materializing the complete archive.
archive_path = Path(status.json()["result"]["destination"]) / "site.zip"
expected_archive = archive_path.read_bytes()
async def download_asgi():
    response = await AsyncClient().request(method="GET", path=job["download_url"], headers=[(b"host", b"api.archivebox.localhost:5797"), (b"x-archivebox-api-key", token.token.encode())])
    assert response.status_code == 200, (response.status_code, dict(response.headers), response.content if not response.streaming else "streaming")
    assert response.is_async
    assert int(response["Content-Length"]) == len(expected_archive)
    assert str(archive_path) in {file.path for file in psutil.Process().open_files()}
    downloaded = b"".join([chunk async for chunk in response.streaming_content])
    assert downloaded == expected_archive
    assert response.closed
    assert str(archive_path) not in {file.path for file in psutil.Process().open_files()}
asyncio.run(download_asgi())
# A killed exporter must not leave a stale lock blocking later jobs.
response = client.post("/api/v1/core/snapshots/export/wacz", json.dumps({"query": query}), content_type="application/json", **headers)
interrupted = Process.objects.get(pk=response.json()["id"])
os.kill(interrupted.pid, signal.SIGSTOP)
response = client.post("/api/v1/core/snapshots/export/html_zip", json.dumps({"query": query}), content_type="application/json", **headers)
following = response.json()
assert following["status"] == "queued" and following["queued_ahead"] == 1, following
interrupted_os_process = psutil.Process(interrupted.pid)
assert interrupted.kill(signal.SIGKILL)
interrupted_os_process.wait(timeout=5)
response = client.get(following["status_url"], **headers)
assert response.status_code == 200 and response.json()["status"] == "running", response.content
following_process = Process.objects.get(pk=following["id"])
assert following_process.wait(timeout=30) == 0, following_process.stderr_file.read_text()
# Real small-budget jobs exercise continuation, queue fairness and cancellation
# without constructing multi-gigabyte test archives.
from archivebox.exports.export_service import launch_export
first_part = launch_export(query=query, user=user, directory=str(Path.cwd() / "exports"), format="wacz", max_bytes=8192, parts=True)
assert first_part.wait(timeout=30) == 0, first_part.stderr_file.read_text()
part_url = f"/api/v1/core/snapshots/exports/{first_part.pk}"
first_status = client.get(part_url, **headers).json()
assert first_status["result"]["remaining"] == 2, first_status
assert first_status["result"]["part"] == 1
assert not Process.objects.filter(parent=first_part, worker_type="site-export").exists()
first_file = Path(first_status["result"]["destination"]) / "site.wacz"
first_bytes = first_file.read_bytes()
response = client.post(first_status["next_url"], **headers)
assert response.status_code == 202, response.content
second_part = response.json()
assert client.post(first_status["next_url"], **headers).json()["id"] == second_part["id"]
second_process = Process.objects.get(pk=second_part["id"])
assert second_process.wait(timeout=30) == 0, second_process.stderr_file.read_text()
second_status = client.get(second_part["status_url"], **headers).json()
assert second_status["result"]["remaining"] == 1 and second_status["result"]["part"] == 2, second_status
assert first_file.read_bytes() == first_bytes
history = client.get("/admin/core/snapshot/export-jobs/", HTTP_HOST="admin.archivebox.localhost:5797", **headers)
assert history.status_code == 200, history.status_code
recent = {item["id"]: item for item in history.json()["jobs"]}
assert recent[first_status["id"]]["download_url"] and not recent[first_status["id"]]["next_url"]
assert recent[second_part["id"]]["next_url"] and recent[second_part["id"]]["ended_at"]
# Hold a real unrelated export so the requested third part waits in the queue.
blocker = launch_export(query=query, user=user, directory=str(Path.cwd() / "exports"), format="wacz", parts=True)
os.kill(blocker.pid, signal.SIGSTOP)
try:
    third_part = client.post(second_status["next_url"], **headers).json()
    assert third_part["status"] == "queued" and third_part["queued_ahead"] == 1, third_part
    cancelled = client.post(third_part["cancel_url"], **headers)
    assert cancelled.status_code == 200, cancelled.content
    assert not Path(third_part["result"]["destination"]).exists()
finally:
    os.kill(blocker.pid, signal.SIGCONT)
assert blocker.wait(timeout=30) == 0, blocker.stderr_file.read_text()
assert first_file.read_bytes() == first_bytes
for ready in (first_status, second_status):
    response = client.get(ready["download_url"], **headers)
    assert response.status_code == 200
    assert f"part-{ready['result']['part']:03d}.wacz" in response["Content-Disposition"]
    assert ready["filename"] in response["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as bundle:
        assert len(json.loads(bundle.read("datapackage.json"))["resources"]) == 1
        assert bundle.testzip() is None
    response.close()
# Replacing a completed job's directory must not redirect its download to a
# different export, even if both jobs belong to the same account.
original = first_file.parent.rename(first_file.parent.with_suffix(".saved"))
first_file.parent.symlink_to(second_status["result"]["destination"], target_is_directory=True)
try:
    assert client.get(first_status["download_url"], **headers).status_code == 404
    history = client.get("/admin/core/snapshot/export-jobs/", HTTP_HOST="admin.archivebox.localhost:5797", **headers)
    assert first_status["id"] not in {item["id"] for item in history.json()["jobs"]}
finally:
    first_file.parent.unlink()
    original.rename(first_file.parent)
# Public jobs use the same worker and become unavailable after visibility changes.
response = client.post("/api/v1/core/snapshots/export/html_zip", json.dumps({"query": query}), content_type="application/json")
assert response.status_code == 202, response.content
public = response.json()
process = Process.objects.get(pk=public["id"])
assert "--public-only" in process.cmd and "--user" not in process.cmd
assert process.wait(timeout=30) == 0, process.stderr_file.read_text()
response = client.get(public["download_url"])
assert response.status_code == 200
with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as bundle:
    assert [page["url"] for page in json.loads(bundle.read("pages.json"))] == [saved[0][0].url]
response.close()
Snapshot.objects.filter(pk=saved[0][0].pk).update(config={"PERMISSIONS": "private"})
response = client.get(public["download_url"])
assert response.status_code == 409, response.content
for snapshot, output, body in saved:
    assert output.read_bytes() == body
print("archive-job-api-ok")
""".replace("FIXTURE_PATH", repr(str(fixture)))
    stdout, stderr, returncode = run_python_cwd(script, cwd=initialized_archive, timeout=60)
    assert returncode == 0, stderr + stdout
    assert "archive-job-api-ok" in stdout


@pytest.mark.parametrize("format", ["rss", "csv", "jsonl"])
def test_domain_metadata_export_uses_shared_native_selection(admin_client, saved_site, format):
    import csv
    import io
    from xml.etree import ElementTree
    from archivebox.machine.models import Process

    response = admin_client.get(
        f"/admin/core/snapshot/export.{format}",
        {"site_scope": "news.ycombinator.com/newest"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200, response.getvalue()
    body = response.getvalue()
    if format == "rss":
        urls = [
            require(item.findtext("description")).splitlines()[0].removeprefix("Original URL: ")
            for item in ElementTree.fromstring(body).findall("channel/item")
        ]
    elif format == "csv":
        urls = [row["url"] for row in csv.DictReader(io.StringIO(body.decode()))]
    else:
        urls = [json.loads(line)["url"] for line in body.decode().splitlines()]
    assert urls == ["https://news.ycombinator.com/newest"]
    assert not Process.objects.filter(worker_type="site-export").exists()


def test_public_site_export_hides_private_metadata(saved_site, tmp_path):
    from archivebox.core.models import Folder, Snapshot, Tag
    from archivebox.exports.snapshot_exports import export_snapshots_to_directory

    snapshot = saved_site[0][0]
    folder = Folder.objects.create(name="Editorial drafts", permissions="private")
    Snapshot.objects.filter(pk=snapshot.pk).update(folder=folder, config={"PERMISSIONS": "public"})
    snapshot.tags.add(Tag.objects.create(name="published"))
    destination = tmp_path / "public"
    export_snapshots_to_directory(Snapshot.objects.filter(pk=snapshot.pk), destination=destination, format="html", public_only=True)
    manifest = (destination / "index.jsonl").read_text()
    assert snapshot.url in manifest and "published" in manifest
    for text in [
        manifest,
        (destination / snapshot.static_archive_path / "index.jsonl").read_text(),
        (destination / "index.html").read_text(),
        (destination / snapshot.static_archive_path / "index.html").read_text(),
    ]:
        assert "published" in text and "Editorial drafts" not in text and str(folder.pk) not in text


def test_public_site_export_discards_revoked_files(saved_site, tmp_path):
    from archivebox.core.models import Snapshot
    from archivebox.exports.snapshot_exports import export_snapshots_to_directory

    snapshot = saved_site[0][0]
    selection = Snapshot.objects.filter(pk=snapshot.pk)
    selection.update(config={"PERMISSIONS": "public"})
    destination = tmp_path / "revoked"

    def revoke(state):
        if state.get("bytes") and not state.get("error"):
            selection.update(config={"PERMISSIONS": "private"})

    with pytest.raises(ValueError, match="selected snapshots changed"):
        export_snapshots_to_directory(selection, destination=destination, format="html", public_only=True, progress=revoke)
    assert not destination.exists()


def test_archive_digest_tracks_consumed_selection_when_folder_membership_changes(saved_site, tmp_path):
    from archivebox.exports.queryset import selection_digest
    from archivebox.core.models import Folder, Snapshot
    from archivebox.exports.snapshot_exports import export_snapshots_to_directory

    first, second = (snapshot for snapshot, _, _ in saved_site[:2])
    folder = Folder.objects.create(name="Export selection", created_by=first.crawl.created_by)
    Snapshot.objects.filter(pk=first.pk).update(folder=folder)
    entered = False
    left = False

    def progress(state):
        nonlocal entered, left
        if not entered:
            Snapshot.objects.filter(pk=second.pk).update(folder=folder)
            entered = True
        elif state.get("pages") == 1 and not left:
            Snapshot.objects.filter(pk=second.pk).update(folder=None, config={"PERMISSIONS": "private"})
            left = True

    destination = tmp_path / "changing-selection"
    report = export_snapshots_to_directory(
        Snapshot.objects.filter(folder=folder),
        destination=destination,
        format="html",
        progress=progress,
    )
    assert entered and left
    assert {page["url"] for page in json.loads((destination / "pages.json").read_text())} == {first.url, second.url}
    assert report["selection_digest"] == selection_digest(Snapshot.objects.filter(pk__in=[first.pk, second.pk]))
    assert report["selection_digest"] != selection_digest(Snapshot.objects.filter(folder=folder))


def test_native_static_zip_keeps_all_snapshots_outputs_and_portable_details(saved_site, tmp_path):
    import shutil
    import subprocess
    import zipfile
    from pathlib import Path

    from archivebox.core.models import ArchiveResult, Snapshot

    first = saved_site[0][0]
    image = Path(__file__).parent / "fixtures/redirected-image/image.png"
    from archivebox.crawls.models import Crawl

    other_crawl = Crawl.objects.create(urls=first.url, created_by=first.crawl.created_by)
    second = Snapshot.objects.create(url=first.url, crawl=other_crawl, config={"PERMISSIONS": "public"})
    saved_image = second.output_dir / "staticfile/image.png"
    saved_image.parent.mkdir(parents=True)
    shutil.copyfile(image, saved_image)
    ArchiveResult.objects.create(
        snapshot=second,
        plugin="staticfile",
        status="succeeded",
        output_str="image.png",
        output_files={"image.png": {"size": image.stat().st_size, "mimetype": "image/png"}},
    )
    # The same URL can appear in more than one crawl. Each detail must
    # preview its own output even though navigation has one target per URL.
    second_html = second.output_dir / "dom/output.html"
    second_html.parent.mkdir()
    shutil.copyfile(saved_site[0][1], second_html)
    ArchiveResult.objects.create(snapshot=second, plugin="dom", status="succeeded", output_str="dom/output.html")
    recording = first.output_dir / "archivewebpage/archive.wacz"
    recording.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parent / "fixtures/memento/iframetest.wacz", recording)
    ArchiveResult.objects.create(snapshot=first, plugin="archivewebpage", status="succeeded", output_str="archivewebpage/archive.wacz")
    # Preserve real repository metadata, including hidden paths in saved Git output.
    repo = tmp_path / "repository"
    subprocess.run(["git", "init", str(repo)], cwd=tmp_path, check=True, capture_output=True)
    git_head = repo / ".git/HEAD"
    saved_head = first.output_dir / "git/.git/HEAD"
    saved_head.parent.mkdir(parents=True)
    shutil.copyfile(git_head, saved_head)
    (first.output_dir / "outside.png").symlink_to(image.resolve())
    first.config = {**first.config, "PRIVATE_SETTING": "private-config-value"}
    first.notes = "private-note-value"
    first.save(update_fields=["config", "notes"])
    first.write_index_jsonl()
    operational_manifest = (first.output_dir / "index.jsonl").read_bytes()
    assert b"private-config-value" in operational_manifest
    destination = tmp_path / "portable"
    call_command("site_export", query=f"id__in={first.pk},{second.pk}", format="html_zip", destination=str(destination))
    with zipfile.ZipFile(destination / "site.zip") as archive:
        records = [json.loads(line) for line in archive.read("index.jsonl").splitlines()]
        assert {record["id"] for record in records} == {str(first.pk), str(second.pk)}
        for snapshot in (first, second):
            relative = snapshot.static_archive_path
            assert f"./{relative}/index.html".encode() in archive.read("index.html")
            details = archive.read(f"{relative}/index.html").decode()
            assert 'class="thumb-card' in details
            assert str(snapshot.output_dir) not in details
            assert "/admin/" not in details
            assert f"{relative}/index.jsonl" in archive.namelist()
            metadata = json.loads(archive.read(f"{relative}/index.jsonl"))
            assert metadata == next(record for record in records if record["id"] == str(snapshot.pk))
            assert metadata["output_dir"] == metadata["link_dir"] == relative
            assert metadata["archive_url"] == f"./{relative}/index.html"
            assert "config" not in metadata and "notes" not in metadata
            assert b"private-config-value" not in archive.read(f"{relative}/index.jsonl")
            assert "private-note-value" not in details
            assert f"{relative}/index.json" not in archive.namelist()
        assert archive.read(f"{second.static_archive_path}/staticfile/image.png") == image.read_bytes()
        assert archive.read(f"{first.static_archive_path}/git/.git/HEAD") == git_head.read_bytes()
        assert f"{first.static_archive_path}/outside.png" not in archive.namelist()
        assert archive.read(f"{first.static_archive_path}/dom/output.html") == saved_site[0][2]
        assert len(json.loads(archive.read("pages.json"))) == 1
        for snapshot in (first, second):
            viewers = [
                archive.read(name)
                for name in archive.namelist()
                if name.startswith(f"{snapshot.static_archive_path}/_archivebox/") and name.endswith("-full.html")
            ]
            if snapshot == first:
                # A recording can open on a different URL from the submitted link.
                assert any(b'data-url="http://localhost:20000/"' in viewer for viewer in viewers)
            page = f"pages/{snapshot.pk}/dom/output.html"
            assert any(f'/{page}"'.encode() in viewer for viewer in viewers)
            assert b"archivebox-links.js" in archive.read(page)
        for snapshot, _, _ in saved_site[1:]:
            assert f"{snapshot.static_archive_path}/index.html" not in archive.namelist()
    assert saved_image.read_bytes() == image.read_bytes()
    assert saved_head.read_bytes() == git_head.read_bytes()
    assert (first.output_dir / "index.jsonl").read_bytes() == operational_manifest


def test_native_static_export_accepts_snapshot_without_html(snapshot, tmp_path):
    import shutil
    from pathlib import Path

    from archivebox.core.models import ArchiveResult

    image = Path(__file__).parent / "fixtures/redirected-image/image.png"
    output = snapshot.output_dir / "screenshot/screenshot.png"
    output.parent.mkdir(parents=True)
    shutil.copyfile(image, output)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_str="screenshot.png",
        output_files={"screenshot.png": {"size": image.stat().st_size, "mimetype": "image/png"}},
    )
    from io import StringIO

    destination = tmp_path / "images"
    stdout = StringIO()
    call_command("site_export", query=f"id={snapshot.pk}", format="html", destination=str(destination), stdout=stdout)
    reports = [json.loads(line) for line in stdout.getvalue().splitlines()]
    totals = [report["total_pages"] for report in reports if "total_pages" in report]
    assert totals and set(totals) == {1}
    assert all(report["pages"] <= report["total_pages"] for report in reports if "pages" in report)
    assert reports[-1]["complete"] is True
    assert (destination / snapshot.static_archive_path / "screenshot/screenshot.png").read_bytes() == image.read_bytes()
    assert 'class="thumb-card' in (destination / snapshot.static_archive_path / "index.html").read_text()
    assert json.loads((destination / "pages.json").read_text()) == []


def test_removed_export_format_is_rejected_across_entry_points(admin_client, saved_site, tmp_path):
    from archivebox.exports.export_service import launch_export
    from archivebox.machine.models import Process

    assert admin_client.get("/admin/core/snapshot/export.replay", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    assert admin_client.get("/api/v1/core/snapshots/export/replay", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    with pytest.raises(ValueError, match="Select an export format"):
        launch_export(query="domain=news.ycombinator.com", directory=str(tmp_path), format="replay")
    with pytest.raises(CommandError, match="invalid choice: 'replay'"):
        call_command("site_export", query="domain=news.ycombinator.com", format="replay", destination=str(tmp_path / "removed"))
    assert not (tmp_path / "removed").exists()
    assert not Process.objects.filter(worker_type="site-export").exists()


def test_snapshot_export_formats_share_query_and_sort(admin_client, saved_site, tmp_path):
    import csv
    import io
    from urllib.parse import parse_qs, urlsplit
    from xml.etree import ElementTree
    from zipfile import ZipFile

    from archivebox.exports.urls import build_snapshot_export_urls

    filters = {"q": "news.ycombinator.com", "search_mode": "url", "domain": "news.ycombinator.com", "sort": "-url,-id"}
    links = build_snapshot_export_urls(filters)
    urls = [links[format] for format in ("csv", "rss", "html_zip")]
    assert all(parse_qs(urlsplit(url).query) == {key: [value] for key, value in filters.items()} for url in urls)
    expected = sorted((snapshot.url for snapshot, _, _ in saved_site), reverse=True)
    csv_response = admin_client.get(links["csv"], HTTP_HOST=ADMIN_TEST_HOST)
    assert csv_response.status_code == 200
    assert [row["url"] for row in csv.DictReader(io.StringIO(csv_response.getvalue().decode()))] == expected
    rss_response = admin_client.get(links["rss"], HTTP_HOST=ADMIN_TEST_HOST)
    assert rss_response.status_code == 200
    rss_items = ElementTree.fromstring(rss_response.getvalue()).findall("./channel/item")
    assert [require(item.findtext("description")).splitlines()[0].removeprefix("Original URL: ") for item in rss_items] == expected
    assert admin_client.get(links["html_zip"], HTTP_HOST=ADMIN_TEST_HOST).json()["count"] == len(expected)
    destination = tmp_path / "snapshot-export"
    call_command("site_export", query=urlsplit(links["html_zip"]).query, format="html_zip", destination=str(destination))
    with ZipFile(destination / "site.zip") as archive:
        assert [row["url"] for row in json.loads(archive.read("pages.json"))] == expected
        assert [json.loads(line)["url"] for line in archive.read("index.jsonl").splitlines()] == expected


@pytest.mark.parametrize("format", ["html_zip", "wacz"])
def test_archive_parts_preserve_selection_and_finished_downloads(export_viewer_bundle, saved_site, tmp_path, format):
    import zipfile
    from pathlib import Path
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.exports.snapshot_exports import export_snapshot_part

    source = Path(__file__).parent / "fixtures/memento/iframetest.wacz"
    for snapshot, _, _ in saved_site:
        path = snapshot.output_dir / "archivewebpage/archive.wacz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.read_bytes())
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="archivewebpage",
            status="succeeded",
            output_str="archivewebpage/archive.wacz",
        )
    queryset = Snapshot.objects.filter(pk__in=[snapshot.pk for snapshot, _, _ in saved_site]).order_by("created_at", "pk")
    # Measure a real single-page export to use the same code with a small budget.
    single = tmp_path / "single"
    export_snapshot_part(queryset.filter(pk=require(queryset.first()).pk), destination=single, format=format, max_bytes=1024**3)
    limit = (single / ("site.wacz" if format == "wacz" else "site.zip")).stat().st_size * 2 + 1024
    if format == "html_zip":
        # The static writer budgets uncompressed files, including HTML copies.
        from archivebox.exports.snapshot_exports import export_snapshots_to_directory

        sizes = []
        for snapshot in queryset:
            unpacked = tmp_path / f"unpacked-{snapshot.pk}"
            export_snapshots_to_directory(queryset.filter(pk=snapshot.pk), destination=unpacked, format="html")
            sizes.append(sum(path.stat().st_size for path in unpacked.rglob("*") if path.is_file()))
        limit = max(sizes) + 1024
    previous = None
    parts = []
    included = []
    for number in range(1, len(saved_site) + 1):
        destination = tmp_path / f"part-{number}"
        report = export_snapshot_part(queryset, destination=destination, format=format, max_bytes=limit, previous=previous)
        assert report["complete"] and report["part"] == number
        archive = destination / ("site.wacz" if format == "wacz" else "site.zip")
        assert archive.stat().st_size <= limit
        assert report["bytes"] == archive.stat().st_size
        assert report["max_bytes"] == limit
        assert (report["remaining_parts"] > 0) == (report["remaining"] > 0)
        with zipfile.ZipFile(archive) as bundle:
            assert bundle.testzip() is None
            if format == "wacz":
                resources = json.loads(bundle.read("datapackage.json"))["resources"]
                included.extend(bundle.read(resource["path"]) for resource in resources)
            else:
                included.extend(page["url"] for page in json.loads(bundle.read("pages.json")))
        parts.append((archive, archive.read_bytes()))
        if not report["remaining"]:
            break
        if number == 1:
            with pytest.raises(ValueError, match="remaining selection changed"):
                export_snapshot_part(
                    queryset.exclude(pk=require(queryset.last()).pk),
                    destination=tmp_path / "changed-selection",
                    format=format,
                    max_bytes=limit,
                    previous=destination,
                )
            assert not (tmp_path / "changed-selection").exists()
        previous = destination
    assert len(parts) > 1
    assert included == ([source.read_bytes()] * len(saved_site) if format == "wacz" else [snapshot.url for snapshot in queryset])
    assert all(path.read_bytes() == original for path, original in parts)
