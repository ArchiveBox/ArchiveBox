from django.contrib.sessions.backends.db import SessionStore
import pytest
import subprocess
from datetime import datetime, timezone as dt_timezone
from importlib.resources import files
from pathlib import Path
from django.contrib.admin.sites import AdminSite
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.urls import reverse
from lxml.html import fromstring
import html
import json
from urllib.parse import urlsplit
from uuid import uuid4
from abx_plugins.plugins.opencode.archivebox.host_cases import (
    test_admin_navigation_hides_agent_link_when_opencode_is_disabled as test_admin_navigation_hides_agent_link_when_opencode_is_disabled,
)


from archivebox.tests.conftest import cli_env, run_archivebox_cmd
from archivebox.tests.conftest import install_real_binary


pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def real_hook_result(tmp_path):
    from archivebox.core.models import ArchiveResult
    from archivebox.tests.conftest import run_test_hook

    snapshot = _create_snapshot()
    snap_dir = Path(snapshot.output_dir)
    output_dir = snap_dir / "hashes"
    output_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "source.txt").write_text("real admin link hook input", encoding="utf-8")
    hook_path = Path(str(files("abx_plugins.plugins.hashes").joinpath("on_Snapshot__93_hashes.py")))
    process = run_test_hook(
        hook_path,
        output_dir,
        config={
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
            "SNAP_DIR": str(snap_dir),
            "SAFE_FLAG": "1",
            "API_KEY": "super-secret-key",
            "ACCESS_TOKEN": "super-secret-token",
            "SHARED_SECRET": "super-secret-secret",
        },
        timeout=30,
        url=snapshot.url,
    )
    process.refresh_from_db()
    assert process.exit_code == 0, process.stderr
    record = process.get_records()[0]
    hashes_file = output_dir / "hashes.json"
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="hashes",
        hook_name=hook_path.name,
        process=process,
        status=record["status"],
        output_str=record["output_str"],
        output_files={
            "hashes.json": {
                "extension": "json",
                "mimetype": "application/json",
                "size": hashes_file.stat().st_size,
            },
        },
        output_size=hashes_file.stat().st_size,
    )
    return snapshot, process, result


def _create_snapshot():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    return Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.STARTED,
    )


def _create_machine():
    from archivebox.machine.models import Machine

    return Machine.objects.create(
        guid=f"test-guid-{uuid4()}",
        hostname="test-host",
        hw_in_docker=False,
        hw_in_vm=False,
        hw_manufacturer="Test",
        hw_product="Test Product",
        hw_uuid=f"test-hw-{uuid4()}",
        os_arch="arm64",
        os_family="darwin",
        os_platform="macOS",
        os_release="14.0",
        os_kernel="Darwin",
        stats={},
        config={},
    )


def _create_iface(machine):
    from archivebox.machine.models import NetworkInterface

    return NetworkInterface.objects.create(
        machine=machine,
        mac_address="00:11:22:33:44:66",
        ip_public="203.0.113.11",
        ip_local="10.0.0.11",
        dns_server="1.1.1.1",
        hostname="test-host",
        iface="en0",
        isp="Test ISP",
        city="Test City",
        region="Test Region",
        country="Test Country",
    )


def _admin_post_request(path):
    request = RequestFactory().post(path)
    request.session = SessionStore()
    setattr(request, "_messages", FallbackStorage(request))
    return request


def _admin_get_request(path="/"):
    from archivebox.config.common import get_config

    request = RequestFactory().get(path, HTTP_HOST="admin.archivebox.localhost:5797")
    setattr(request, "archivebox_config", get_config())
    return request


@pytest.fixture
def running_process_record(initialized_archive):
    from archivebox.machine.models import Machine, Process, psutil

    cmd = ["archivebox", "manage", "shell"]
    popen = run_archivebox_cmd(
        ["manage", "shell"],
        cwd=initialized_archive,
        env=cli_env(live=True),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        capture_output=False,
        wait=False,
    )
    try:
        os_process = psutil.Process(popen.pid)
        process = Process.objects.create(
            machine=Machine.current(),
            process_type=Process.TypeChoices.ORCHESTRATOR,
            pwd=str(initialized_archive),
            cmd=cmd,
            pid=popen.pid,
            started_at=datetime.fromtimestamp(os_process.create_time(), tz=dt_timezone.utc),
            status=Process.StatusChoices.RUNNING,
        )
        yield process
    finally:
        assert popen.stdin is not None
        popen.stdin.close()
        popen.wait(timeout=20)


def test_archiveresult_admin_links_plugin_and_process(real_hook_result):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin, render_archiveresults_list
    from archivebox.core.models import ArchiveResult

    snapshot, process, result = real_hook_result
    iface = process.iface
    assert iface is not None

    admin = ArchiveResultAdmin(ArchiveResult, AdminSite())

    plugin_html = str(admin.plugin_with_icon(result))
    process_html = str(admin.process_link(result))

    assert "/admin/environment/plugins/builtin.hashes/" in plugin_html
    assert f"/admin/machine/process/{process.id}/change" in process_html
    assert f"<code>{process.pid}</code>" in process_html
    assert "<code>-</code>" not in process_html

    machine_html = str(admin.machine_link(result))
    assert f"/admin/machine/machine/{iface.machine.id}/change" in machine_html
    assert machine_html == f'<a href="/admin/machine/machine/{iface.machine.id}/change/">{iface.machine.hostname}</a>'

    ArchiveResult.objects.filter(id=result.id).update(end_ts=datetime(2026, 8, 1, 12, 34, 56, tzinfo=dt_timezone.utc))
    with CaptureQueriesContext(connection) as captured_queries:
        inline_html = str(render_archiveresults_list(ArchiveResult.objects.filter(id=result.id)))
    result_queries = [query for query in captured_queries if 'FROM "core_archiveresult"' in query["sql"]]
    assert len(result_queries) == 1, [query["sql"] for query in result_queries]
    for query in captured_queries:
        assert all(f'"machine_process"."{field}"' not in query["sql"] for field in ("env", "stdout", "stderr"))
    assert reverse("admin:core_archiveresult_replay_command", args=[result.pk]) in inline_html
    assert f"/admin/machine/process/{process.id}/change" in inline_html
    assert f">{process.pid}</a>" in inline_html
    assert ">-</a>" not in inline_html
    assert "overflow-x: auto; overflow-y: hidden" in inline_html
    assert "min-width: 1100px" in inline_html
    assert inline_html.count('class="archive-results-plugin"') == 2
    assert inline_html.count('class="archive-results-output"') == 2
    assert inline_html.count('class="archive-results-files"') == 2
    assert inline_html.count('class="archive-results-completed"') == 2
    assert 'class="archive-results-actions"' in inline_html
    assert "display: block; max-width: 280px; overflow: hidden; text-overflow: ellipsis;" in inline_html
    assert '<wbr> <span style="white-space: nowrap;">' in inline_html

    admin_css = (Path(__file__).parents[1] / "templates" / "static" / "admin.css").read_text()
    assert ".archive-results-table th,\n.archive-results-table td {\n    word-break: normal;" in admin_css
    assert ".archive-results-table .archive-results-plugin {\n    min-width: 120px;" in admin_css
    assert ".archive-results-table .archive-results-output {\n    min-width: 180px;" in admin_css
    assert ".archive-results-table .archive-results-files {\n    width: 52px;\n    min-width: 52px;" in admin_css
    assert ".archive-results-table .archive-results-completed {\n    min-width: 96px;\n    white-space: normal;" in admin_css
    assert ".archive-results-table .archive-results-actions a,\n.archive-results-table .archive-results-actions button {" in admin_css
    assert "margin: 0;\n    width: 28px;\n    height: 28px;" in admin_css


@pytest.mark.django_db(transaction=True)
def test_deleting_binary_and_process_records_preserves_results(real_hook_result, admin_client):
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin, build_abx_dl_replay_command, render_archiveresults_list
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.admin import ProcessAdmin
    from archivebox.machine.models import Process

    snapshot, process, result = real_hook_result
    binary = install_real_binary("python3", machine=process.machine)
    process.binary = binary
    process.save(update_fields=["binary"])

    binary.delete()
    process.refresh_from_db()
    assert process.binary_id is None
    assert process.cmd_version == ""
    assert process.bin_abspath == ""
    assert "binary_id" not in process.to_json()
    assert ProcessAdmin(Process, AdminSite()).binary_link(process) == "-"

    process.delete()
    result.refresh_from_db()
    assert result.process_id is None
    assert ArchiveResult.objects.filter(id=result.id).exists()
    assert result.pwd == str(result.output_dir)
    assert result.cmd == []
    assert result.cmd_version == ""
    assert result.binary is None
    assert result.iface is None
    assert result.machine is None
    assert result.timeout == 120
    result_json = result.to_json()
    assert result_json["pwd"] == str(result.output_dir)
    assert "process_id" not in result_json

    admin = ArchiveResultAdmin(ArchiveResult, AdminSite())
    assert admin.process_link(result) == "-"
    assert admin.machine_link(result) == "-"
    assert "cd " in build_abx_dl_replay_command(result)
    url = reverse("admin:core_archiveresult_replay_command", args=[result.pk])
    response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json()["command"] == build_abx_dl_replay_command(result)
    assert "hashes" in render_archiveresults_list(ArchiveResult.objects.filter(id=result.id))


def test_snapshot_admin_zip_links(real_hook_result):
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.models import Snapshot

    snapshot, _process, _result = real_hook_result
    admin = SnapshotAdmin(Snapshot, AdminSite())
    admin.request = _admin_get_request()

    files_url = admin.get_snapshot_files_url(snapshot)
    zip_url = admin.get_snapshot_zip_url(snapshot)

    assert html.escape(zip_url, quote=True) not in str(admin.files(snapshot))
    assert html.escape(files_url, quote=True) in str(admin.size_with_stats(snapshot))
    actions = str(admin.admin_actions(snapshot))
    assert f'href="{html.escape(zip_url, quote=True)}"' in actions


@pytest.mark.usefixtures("configured_single_domain_admin")
def test_snapshot_file_icons_link_to_migrated_root_outputs_and_show_all_plugins(live_server, admin_user, browser_runtime):
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.core.routes_util import build_snapshot_files_url

    snapshot = _create_snapshot()
    output_path = Path(snapshot.output_dir) / "singlefile.html"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("<html>migrated singlefile</html>", encoding="utf-8")
    root_result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="singlefile",
        hook_name="on_Snapshot__50_singlefile.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="singlefile.html",
        output_files={"singlefile.html": {"size": output_path.stat().st_size, "root_relative": True}},
        output_size=output_path.stat().st_size,
    )
    admin = SnapshotAdmin(Snapshot, AdminSite())
    admin.request = _admin_get_request()
    admin.request.user = admin_user
    result_admin = ArchiveResultAdmin(ArchiveResult, AdminSite())
    result_admin.request = admin.request
    assert result_admin.get_output_files_url(root_result) == build_snapshot_files_url(
        str(snapshot.id),
        request=admin.request,
        config=getattr(admin.request, "archivebox_config"),
    )
    assert result_admin.get_output_zip_url(root_result).endswith("/?files=1&download=zip")
    file_icons = str(admin.files(snapshot))
    expected_path = f"/{snapshot.archive_path_from_db}"
    assert expected_path in html.unescape(file_icons)
    assert f"/{snapshot.archive_path_from_db}/singlefile/" not in html.unescape(file_icons)
    assert "files-icon-pile--html" in file_icons
    # Verify the rendered defaults as well as explicit styles: compact rows omit
    # redundant CSS variables, but the popup must retain its size and centering.
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        # File columns are visible in the full table layout.
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        page.goto(f"{live_server.url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        pile = page.locator(".files-icon-pile--html")
        expect(pile.locator(".files-icon-pile-popup")).to_have_count(0)
        assert urlsplit(pile.locator(".files-icon-pile-top").get_attribute("href")).path == expected_path
        artwork = pile.locator(".files-icon-pile-top img")
        expect(artwork).to_have_js_property("naturalWidth", 16)
        icon_response = page.request.get(f"{live_server.url}{artwork.get_attribute('src')}")
        assert icon_response.status == 200
        assert icon_response.headers["cache-control"] == "public, max-age=31536000, immutable"
        pile.locator(".files-icon-pile-top").hover()
        popup = pile.locator(".files-icon-pile-popup")
        expect(popup).to_be_visible()
        assert popup.evaluate("el => el.getBoundingClientRect().width") == 116
        member = popup.locator("a")
        expect(member).to_have_attribute("data-tooltip", "singlefile")
        expect(member.locator("img")).to_have_attribute("src", artwork.get_attribute("src"))
        expect(popup.locator(".files-icon-pile-label")).to_have_text("Web")
        assert urlsplit(member.get_attribute("href")).fragment == "singlefile"
        assert pile.locator(".files-icon-pile-cover").get_attribute("href") == member.get_attribute("href")
        assert member.evaluate("el => parseFloat(getComputedStyle(el).left) + el.getBoundingClientRect().width / 2") == 58
        output_url = member.get_attribute("href")
        cover = pile.locator(".files-icon-pile-cover")
        cover.focus()
        page.keyboard.press("Tab")
        expect(member).to_be_focused()
        cover.click()
        assert output_url is not None
        expect(page).to_have_url(output_url)
        expect(page.locator('.selected-card[data-plugin-name="singlefile"]')).to_be_visible()
        browser.close()
    assert "files-icon-pile-popup" not in file_icons
    assert "interestfor=" not in file_icons
    assert 'style="font-size: 1em; opacity: 0.8;"' not in file_icons
    assert 'data-tooltip="Web"' in file_icons
    assert 'title="singlefile"' not in file_icons

    plugin_result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        hook_name="on_Snapshot__50_screenshot.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="screenshot/screenshot.png",
        output_files={"screenshot/screenshot.png": {"size": 1}},
        output_size=1,
    )
    assert result_admin.get_output_files_url(plugin_result) == build_snapshot_files_url(
        str(snapshot.id),
        "screenshot",
        request=admin.request,
        config=getattr(admin.request, "archivebox_config"),
    )
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="papersdl",
        hook_name="on_Snapshot__50_papersdl.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="papersdl/paper.pdf",
        output_files={"papersdl/paper.pdf": {"size": 1}},
        output_size=1,
    )
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="archivedotorg",
        hook_name="on_Snapshot__50_archivedotorg.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="archivedotorg/output.html",
        output_files={"archivedotorg/output.html": {"size": 1}},
        output_size=1,
    )
    file_icons = str(admin.files(snapshot))
    assert "files-icon-plugin--screenshot" in file_icons
    assert "files-icon-pile--images" in file_icons
    assert "files-icon-plugin--papersdl" in file_icons
    assert "files-icon-pile--embedded_media" in file_icons
    assert "files-icon-pile--other" not in file_icons
    assert "archivedotorg" not in file_icons

    for number in range(15):
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=f"extra_plugin_{number}",
            hook_name=f"on_Snapshot__{number:02d}_extra.py",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            output_str=f"extra_plugin_{number}/output.txt",
            output_files={f"extra_plugin_{number}/output.txt": {"size": 1}},
            output_size=1,
        )
    all_file_icons = str(admin.files(snapshot))
    piles = fromstring(all_file_icons).find_class("files-icon-pile")
    assert sum(len(json.loads(pile.get("data-files-icons"))) for pile in piles) == 18
    assert all_file_icons.count("<a href=") == len(piles)
    assert "+" not in all_file_icons

    from django.template.loader import render_to_string

    cards_html = render_to_string("core/snapshot_output_cards.html", snapshot.get_html_details_context(request=admin.request))
    folder_links = fromstring(cards_html).xpath('.//a[@aria-label="Open singlefile output folder"]')
    assert len(folder_links) == 1
    assert folder_links[0].get("href") == result_admin.get_output_files_url(root_result)
    assert folder_links[0].get("data-no-preview") == "1"
    assert folder_links[0].get("title") == "Open output folder"


def test_archiveresult_admin_zip_links():
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin
    from archivebox.core.models import ArchiveResult

    snapshot = _create_snapshot()
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        hook_name="on_Snapshot__06_wget.finite.bg.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="Saved output",
    )

    admin = ArchiveResultAdmin(ArchiveResult, AdminSite())
    admin.request = _admin_get_request()
    zip_url = admin.get_output_zip_url(result)

    for markup in (str(admin.zip_link(result)), str(admin.admin_actions(result))):
        assert f'href="{html.escape(zip_url, quote=True)}"' in markup


def test_archiveresult_admin_summary_and_view_link_are_result_scoped(real_hook_result):
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import build_snapshot_detail_url

    snapshot, _process, result = real_hook_result
    sibling_dir = Path(snapshot.output_dir) / "wget"
    sibling_dir.mkdir(parents=True, exist_ok=True)
    (sibling_dir / "sibling-only.html").write_text("other result", encoding="utf-8")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        hook_name="on_Snapshot__06_wget.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_files={"sibling-only.html": {"size": 12}},
    )

    admin = ArchiveResultAdmin(ArchiveResult, AdminSite())
    admin.request = _admin_get_request()
    summary = str(admin.output_summary(result))
    assert "hashes.json" in summary
    assert "sibling-only.html" not in summary
    assert "source.txt" not in summary

    no_file_result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        hook_name="on_Snapshot__01_title.py",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="A page title",
    )
    no_file_summary = str(admin.output_summary(no_file_result))
    assert "A page title" in no_file_summary
    assert "hashes.json" not in no_file_summary
    assert "sibling-only.html" not in no_file_summary
    assert "source.txt" not in no_file_summary

    expected_view_url = build_snapshot_detail_url(
        snapshot.archive_path_from_db,
        output_path=result.embed_path(),
        request=admin.request,
        config=getattr(admin.request, "archivebox_config"),
    )
    assert admin.get_output_view_url(result) == expected_view_url
    assert admin.get_output_view_url(no_file_result).endswith("#title")
    assert html.escape(expected_view_url, quote=True) in str(admin.admin_actions(result))
    assert html.escape(admin.get_output_files_url(result), quote=True) in str(admin.admin_actions(result))


def test_archiveresult_admin_copy_command_redacts_sensitive_env_keys(real_hook_result, client, admin_user):
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.core.admin_archiveresults import ArchiveResultAdmin
    from archivebox.core.models import ArchiveResult

    _, process, result = real_hook_result
    assert process.env["SAFE_FLAG"] == "1"

    admin = ArchiveResultAdmin(ArchiveResult, AdminSite())
    admin.request = _admin_get_request()
    cmd_html = str(admin.cmd_str(result))

    assert "SAFE_FLAG" not in cmd_html
    assert "https://example.com" in cmd_html
    command_url = fromstring(cmd_html).xpath("//button/@data-command-url")[0]
    anonymous = client.get(command_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert anonymous.status_code == 302 and "/admin/login/" in anonymous.url
    client.force_login(admin_user)
    response = client.get(command_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    command = response.json()["command"]
    assert "SAFE_FLAG=1" in command
    assert "https://example.com" in command
    for text in (cmd_html, command):
        assert "API_KEY" not in text
        assert "ACCESS_TOKEN" not in text
        assert "SHARED_SECRET" not in text
        assert "super-secret-key" not in text
        assert "super-secret-token" not in text
        assert "super-secret-secret" not in text


@pytest.mark.django_db(transaction=True)
def test_process_admin_links_binary_and_iface(real_hook_result, admin_client):
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.machine.admin import ProcessAdmin
    from archivebox.machine.models import Process

    _, process, result = real_hook_result
    iface = process.iface
    assert iface is not None
    binary = install_real_binary("python3", machine=process.machine)
    process.binary = binary
    process.save(update_fields=["binary"])

    admin = ProcessAdmin(Process, AdminSite())

    binary_html = str(admin.binary_link(process))
    iface_html = str(admin.iface_link(process))

    assert f"/admin/machine/binary/{binary.id}/change" in binary_html
    assert f"/admin/machine/networkinterface/{iface.id}/change" in iface_html
    assert result.hook_name in binary_html

    for route, record in (("core_archiveresult", result), ("machine_process", process)):
        response = admin_client.get(reverse(f"admin:{route}_change", args=[record.pk]), HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        doc = fromstring(response.content)
        binary_url = reverse("admin:machine_binary_change", args=[binary.pk])
        (node,) = doc.xpath('//a[contains(@class, "ab-node") and @href=$url]', url=binary_url)
        assert binary.name in node.text_content()
        assert "93_hashes.py" in node.text_content()
        if record == result:
            (card,) = doc.find_class("result-binary")
            assert binary.name in card.text_content()
            assert result.hook_name in card.text_content()
            assert binary.version in card.text_content() and str(binary.abspath) in card.text_content()
            assert result.hook_name not in doc.find_class("result-heading")[0].text_content()


def test_process_admin_kill_actions_only_terminate_running_processes(running_process_record):
    from archivebox.machine.admin import ProcessAdmin
    from archivebox.machine.models import Machine, Process

    running = running_process_record
    exited = Process.objects.create(
        machine=Machine.current(),
        process_type=Process.TypeChoices.ORCHESTRATOR,
        pwd=running.pwd,
        cmd=running.cmd,
        status=Process.StatusChoices.EXITED,
    )

    admin = ProcessAdmin(Process, AdminSite())
    request = _admin_post_request("/admin/machine/process/")

    admin.kill_processes(request, Process.objects.filter(pk__in=[running.pk, exited.pk]).order_by("created_at"))

    running.refresh_from_db()
    assert running.status == Process.StatusChoices.EXITED
    assert running.exit_code is not None
    messages = [message.message for message in get_messages(request)]
    assert any("Killed 1 running process" in msg for msg in messages)
    assert any("Skipped 1 process" in msg for msg in messages)


def test_process_admin_object_kill_action_redirects_and_skips_exited(real_hook_result):
    from archivebox.machine.admin import ProcessAdmin
    from archivebox.machine.models import Process

    _, process, _ = real_hook_result

    admin = ProcessAdmin(Process, AdminSite())
    request = _admin_post_request(f"/admin/machine/process/{process.pk}/change/")

    response = admin.kill_process(request, process)

    assert response.status_code == 302
    assert response.url == reverse("admin:machine_process_change", args=[process.pk])
    process.refresh_from_db()
    assert process.status == Process.StatusChoices.EXITED
    messages = [message.message for message in get_messages(request)]
    assert any("Skipped 1 process" in msg for msg in messages)


def test_process_admin_output_summary_uses_archiveresult_output_files(real_hook_result):
    from archivebox.machine.admin import ProcessAdmin
    from archivebox.machine.models import Process
    from archivebox.misc.logging_util import printable_filesize

    _, process, result = real_hook_result
    expected_size = sum(int(metadata["size"]) for metadata in result.output_files.values())

    admin = ProcessAdmin(Process, AdminSite())

    output_html = str(admin.output_summary(process))

    assert f"{len(result.output_files)} file" in output_html
    assert printable_filesize(expected_size) in output_html


@pytest.mark.parametrize("view_name", ["admin:core_snapshot_changelist", "admin:core_snapshot_change"])
def test_snapshot_admin_keeps_request_on_each_rendered_response(client, admin_user, view_name):
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    snapshot = _create_snapshot()
    client.force_login(admin_user)
    url = reverse(view_name, args=[snapshot.pk] if view_name.endswith("_change") else [])
    first = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert first.status_code == 200
    context_key = "adminform" if view_name.endswith("_change") else "cl"
    first_admin = first.context[context_key].model_admin
    second = client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert second.status_code == 200
    second_admin = second.context[context_key].model_admin
    assert first_admin is not second_admin
    assert first_admin.request is first.wsgi_request
    assert second_admin.request is second.wsgi_request


def test_concurrent_snapshot_admin_lists_keep_icons_and_page_sizes(live_server, client, admin_user):
    from concurrent.futures import ThreadPoolExecutor
    import re
    import threading
    from urllib.parse import urlsplit
    from urllib.request import Request, urlopen
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    for index in range(60):
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://example.com/{index}",
            status=Snapshot.StatusChoices.SEALED,
            title=f"Concurrent page {index}",
        )
        output = Path(snapshot.output_dir) / "singlefile" / "singlefile.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(f"<html><body>Concurrent page {index}</body></html>")
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="singlefile",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
            output_str="singlefile/singlefile.html",
            output_size=output.stat().st_size,
            output_files={"singlefile.html": {"size": output.stat().st_size, "mimetype": "text/html"}},
        )
    client.force_login(admin_user)
    cookie = "; ".join(f"{key}={value.value}" for key, value in client.cookies.items())
    host = f"admin.archivebox.localhost:{urlsplit(live_server.url).port}"

    def read(embedded, barrier=None):
        if barrier is not None:
            barrier.wait()
        query = f"?_embedded=crawl&per_page=200&crawl__id__exact={crawl.pk}" if embedded else ""
        request = Request(
            live_server.url + reverse("admin:core_snapshot_changelist") + query,
            headers={"Host": host, "Cookie": cookie},
        )
        with urlopen(request, timeout=60) as response:
            body = response.read().decode()
            assert response.status == 200
        return {
            "embedded": embedded,
            "rows": len(re.findall('name="_selected_action"', body)),
            "icons": body.count('id="abx-file-icon-singlefile"'),
        }

    sequential = [read(False), read(True)]
    assert sequential == [
        {"embedded": False, "rows": 50, "icons": 1},
        {"embedded": True, "rows": 60, "icons": 1},
    ]
    barrier = threading.Barrier(8)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda index: read(bool(index % 2), barrier), range(8)))
    assert all(result["rows"] == (60 if result["embedded"] else 50) and result["icons"] == 1 for result in results), results


@pytest.mark.usefixtures("configured_single_domain_admin")
def test_admin_theme_preference(live_server, admin_user, browser_runtime):
    from playwright.sync_api import expect, sync_playwright

    from archivebox.machine.models import Machine

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(color_scheme="dark")
        page.goto(f"{live_server.url}/admin/login/?next=/admin/")
        expect(page.locator("html")).to_have_css("color-scheme", "light")
        page.locator("#id_username").fill(admin_user.username)
        page.locator("#id_password").fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.locator(".navbar-user-menu summary").click()
        switch = page.get_by_role("switch", name="Dark mode")
        switch.press("Space")
        expect(switch).to_be_checked()
        expect(page.locator(".navbar-user-menu .navbar-menu")).to_have_css("background-color", "rgb(30, 30, 30)")
        page.goto(f"{live_server.url}/admin/core/snapshot/")
        expect(page.locator(".folder-sidebar")).to_have_css("background-color", "rgb(30, 30, 30)")
        page.set_viewport_size({"width": 360, "height": 760})
        page.locator(".navbar-user-menu summary").click()
        switch.click()
        expect(switch).not_to_be_checked()
        page.reload()
        expect(page.locator("html")).to_have_css("color-scheme", "light")
        browser.close()

    machine = Machine.current()
    machine.config = {**machine.config, "UI_THEME": "dark"}
    machine.save(update_fields=["config"])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(color_scheme="light")
        page.goto(f"{live_server.url}/admin/login/")
        expect(page.locator("html")).to_have_css("color-scheme", "dark")
        browser.close()
