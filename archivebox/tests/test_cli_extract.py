#!/usr/bin/env python3
# ci-workers: 2
# The extract commands each start a supervisor and Chrome. Bound simultaneous
# cold browser launches on the same runner without changing readiness limits.
"""Tests for archivebox extract command."""

from archivebox.tests import streaming_content, require
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from abx_plugins import get_plugins_dir
from django.test import Client
from django.db import connection
from django.test.utils import CaptureQueriesContext

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.routes_util import build_snapshot_url
from archivebox.tests.conftest import cli_env, create_admin_and_token, find_snapshot_dir, parse_jsonl_output, run_archivebox_cmd

from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def archive_with_extractors(initialized_archive):
    result = run_archivebox_cmd(["install", "wget", "title"], cwd=initialized_archive, timeout=600)
    assert result.returncode == 0, result.stderr or result.stdout
    return initialized_archive


def test_extract_runs_on_existing_snapshots(archive_with_extractors):
    """Extract runs a requested plugin for an existing snapshot."""
    initialized_archive = archive_with_extractors
    env = cli_env(PLUGINS="wget,title")

    create_result = run_archivebox_cmd(
        ["snapshot", "create", "https://archivebox.io/tests/"],
        cwd=initialized_archive,
        env=env,
        check=True,
    )
    snapshot = next(record for record in parse_jsonl_output(create_result.stdout) if record.get("type") == "Snapshot")
    snapshot_id = snapshot["id"]

    result = run_archivebox_cmd(
        ["extract", "--plugins=wget,title", snapshot_id],
        cwd=initialized_archive,
        env=env,
        timeout=90,
    )

    assert result.returncode == 0, result.stderr or result.stdout

    records = parse_jsonl_output(result.stdout)
    result_records = {
        record["plugin"]: record
        for record in records
        if record.get("type") == "ArchiveResult" and record.get("snapshot_id") == snapshot_id and record.get("plugin") in {"wget", "title"}
    }
    assert set(result_records) == {"wget", "title"}, records
    assert result_records["title"]["status"] == ArchiveResult.StatusChoices.SUCCEEDED
    assert result_records["title"]["output_str"] == "ArchiveBox Test Page"
    assert result_records["wget"]["status"] == ArchiveResult.StatusChoices.SUCCEEDED
    assert result_records["wget"]["output_str"] == "wget/archivebox.io/tests/index.html"

    with use_archivebox_db(initialized_archive):
        archiveresults = {row.plugin: row for row in ArchiveResult.objects.filter(snapshot_id=snapshot_id, plugin__in=("wget", "title"))}

    snapshot_dir = find_snapshot_dir(initialized_archive, snapshot_id)
    assert snapshot_dir is not None
    title_path = snapshot_dir / "title" / "title.txt"
    wget_path = snapshot_dir / "wget" / "archivebox.io" / "tests" / "index.html"
    warc_files = list((snapshot_dir / "wget" / "warc").glob("*.warc.gz"))
    assert title_path.is_file()
    assert wget_path.is_file()
    assert warc_files
    assert title_path.read_text(encoding="utf-8").strip() == "ArchiveBox Test Page"
    assert "ArchiveBox Test Page" in wget_path.read_text(encoding="utf-8")
    assert archiveresults["title"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults["title"].output_str == "ArchiveBox Test Page"
    assert archiveresults["title"].output_files["title.txt"]["size"] == title_path.stat().st_size
    assert archiveresults["wget"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults["wget"].output_str == "wget/archivebox.io/tests/index.html"
    assert archiveresults["wget"].output_files["archivebox.io/tests/index.html"]["size"] == wget_path.stat().st_size

    token = create_admin_and_token(initialized_archive)
    with use_archivebox_db(initialized_archive):
        with CaptureQueriesContext(connection) as queries:
            response = Client().get(
                f"/api/v1/core/snapshot/{snapshot_id}",
                HTTP_HOST="api.archivebox.localhost",
                HTTP_X_ARCHIVEBOX_API_KEY=token,
            )
        assert response.status_code == 200, response.content
        returned = {row["plugin"]: row for row in response.json()["archiveresults"]}
        for plugin, result in archiveresults.items():
            assert returned[plugin]["cmd"] == result.cmd
            assert returned[plugin]["cmd_version"] == result.cmd_version
            assert returned[plugin]["pwd"] == result.pwd
        # Each real hook owns a Process and Binary. Metadata reads must fetch
        # them with the result rows, not run two extra queries per plugin.
        related_lookups = [
            query["sql"] for query in queries if 'FROM "machine_process"' in query["sql"] or 'FROM "machine_binary"' in query["sql"]
        ]
        assert related_lookups == []


def test_wget_literal_percent_output_url_serves_captured_file(initialized_archive, snapshot, live_server, browser_runtime):
    """Open the real HedgeDoc link-interstitial file saved by wget."""
    import shutil
    from urllib.parse import quote
    from playwright.sync_api import expect, sync_playwright

    source_url = "https://docs.sweeting.me/_link?url=http%3A%2F%2Farchive.org%2F"
    ui_snapshot = snapshot
    env = cli_env(PLUGINS="wget", SAVE_WGET="True")

    created = run_archivebox_cmd(["snapshot", "create", source_url], cwd=initialized_archive, env=env, check=True)
    snapshot_id = next(record["id"] for record in parse_jsonl_output(created.stdout) if record.get("type") == "Snapshot")
    extracted = run_archivebox_cmd(
        ["extract", "--plugins=wget", snapshot_id],
        cwd=initialized_archive,
        env=env,
        timeout=90,
    )
    assert extracted.returncode == 0, extracted.stderr or extracted.stdout

    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get(id=snapshot_id)
        wget = ArchiveResult.objects.get(snapshot=snapshot, plugin="wget")
        assert wget.status == ArchiveResult.StatusChoices.SUCCEEDED
        output_path = wget.embed_path()
        assert output_path and "%3A" in output_path, output_path
        captured = Path(snapshot.output_dir) / output_path
        assert captured.is_file()
        captured_bytes = captured.read_bytes()
        assert captured_bytes and b"html" in captured_bytes.lower()

        target = urlsplit(build_snapshot_url(snapshot_id, output_path))
        assert "%253A" in target.path and "%252F" in target.path
        response = Client().get(target.path, {"raw": "1"}, HTTP_HOST=target.netloc)
        assert response.status_code == 200, (target, response.status_code)
        assert b"".join(streaming_content(response)) == captured_bytes
        preview = Client().get(f"{target.path}?preview=1", HTTP_HOST=target.netloc)
        assert preview.status_code == 200
        card = Client().get(f"/_card/{wget.id}", HTTP_HOST=target.netloc)
        assert card.status_code == 200
        assert target.path in card.content.decode()

        captured_wget_dir = Path(ui_snapshot.output_dir) / "wget"
        shutil.copytree(Path(snapshot.output_dir) / "wget", captured_wget_dir, dirs_exist_ok=True)
        captured_result = {
            "hook_name": wget.hook_name,
            "output_str": wget.output_str,
            "output_files": wget.output_files,
            "output_size": wget.output_size,
        }

    # Exercise the actual captured file through the snapshot detail UI and its
    # iframe preview. The second hash-driven selection must retain literal `%`
    # sequences in wget's filesystem filename.
    from archivebox.machine.models import Machine

    machine = Machine.current()
    port = urlsplit(live_server.url).port
    machine.config = {
        **(machine.config or {}),
        "BASE_URL": f"http://archivebox.localhost:{port}",
        "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay",
    }
    machine.save(update_fields=["config"])
    ui_snapshot.permissions = "public"
    ui_snapshot.save(update_fields=["permissions"])
    ArchiveResult.objects.create(
        snapshot=ui_snapshot,
        plugin="wget",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        **captured_result,
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(browser_runtime["chrome_binary"]),
            args=["--host-resolver-rules=MAP *.archivebox.localhost 127.0.0.1"],
        )
        page = browser.new_page()
        page.goto(f"http://web.archivebox.localhost:{port}{ui_snapshot.get_absolute_url()}/index.html", wait_until="domcontentloaded")
        expected_path = quote(str(output_path), safe="/@=")
        page.evaluate("""() => {
            window.__previewHashChanges = 0;
            window.addEventListener('hashchange', () => window.__previewHashChanges++);
        }""")
        page.locator(".output-stack-html").click()
        page.wait_for_function("window.__previewHashChanges > 0")

        link = page.locator('.stack-tray .thumb-card[data-plugin-name="wget"] a[target="preview"]').first
        assert expected_path in require(link.get_attribute("href"))
        frame = page.locator("#main-frame")
        assert expected_path in require(frame.get_attribute("src"))
        preview = page.frame_locator("#main-frame").frame_locator("#document")
        # Setting the iframe src does not mean its document has finished loading.
        expect(preview.locator("body")).to_contain_text("External link")
        expect(preview.locator("body")).to_contain_text("Continue to external page")

        page.reload(wait_until="domcontentloaded")
        frame = page.locator("#main-frame")
        assert expected_path in require(frame.get_attribute("src"))
        preview = page.frame_locator("#main-frame").frame_locator("#document")
        expect(preview.locator("body")).to_contain_text("External link")
        expect(preview.locator("body")).to_contain_text("Continue to external page")
        browser.close()


def test_extract_runs_custom_plugin_discovered_from_data_dir(initialized_archive):
    """Custom plugins discovered by ArchiveBox must execute through abx-dl."""
    custom_plugin_name = "custom_parse_txt_urls"
    custom_plugin_dir = initialized_archive / "custom_plugins" / custom_plugin_name
    shutil.copytree(Path(get_plugins_dir()) / "parse_txt_urls", custom_plugin_dir)
    # abx-dl checks that the manifest names the directory being loaded.
    # This copy must register separately from the bundled parser.
    manifest_path = custom_plugin_dir / "config.json"
    manifest = json.loads(manifest_path.read_text())
    # The copied hook still reads the original schema's enable flag even
    # though only the custom plugin is selected for extraction.
    enabled_key = f"{manifest['name'].upper()}_ENABLED"
    manifest["name"] = custom_plugin_name
    manifest_path.write_text(json.dumps(manifest))
    input_path = initialized_archive / "custom-plugin-input.txt"
    input_path.write_text("https://example.com\nhttps://example.org\n", encoding="utf-8")
    env = cli_env({enabled_key: "True"}, PLUGINS=f"{custom_plugin_name},hashes", HASHES_ENABLED="True")

    create_result = run_archivebox_cmd(
        ["snapshot", "create", "https://archivebox.example/custom-plugin-input"],
        cwd=initialized_archive,
        env=env,
    )
    assert create_result.returncode == 0, create_result.stderr or create_result.stdout
    snapshot = next(record for record in parse_jsonl_output(create_result.stdout) if record.get("type") == "Snapshot")

    with use_archivebox_db(initialized_archive):
        staticfile_dir = Snapshot.objects.get(id=snapshot["id"]).output_dir / "staticfile"
    staticfile_dir.mkdir(parents=True)
    shutil.copy2(input_path, staticfile_dir / input_path.name)

    result = run_archivebox_cmd(
        ["extract", f"--plugins={custom_plugin_name},hashes", snapshot["id"]],
        cwd=initialized_archive,
        env=env,
        timeout=90,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    records = parse_jsonl_output(result.stdout)
    custom_result = next(
        record for record in records if record.get("type") == "ArchiveResult" and record.get("plugin") == custom_plugin_name
    )
    hashes_result = next(record for record in records if record.get("type") == "ArchiveResult" and record.get("plugin") == "hashes")
    assert custom_result["status"] == ArchiveResult.StatusChoices.SUCCEEDED, custom_result
    assert custom_result["output_str"] == "2 URLs parsed"
    assert hashes_result["status"] == ArchiveResult.StatusChoices.SUCCEEDED, hashes_result

    snapshot_dir = find_snapshot_dir(initialized_archive, snapshot["id"])
    assert snapshot_dir is not None
    urls_path = snapshot_dir / custom_plugin_name / "urls.jsonl"
    hashes_path = snapshot_dir / "hashes" / "hashes.json"
    assert urls_path.is_file()
    assert hashes_path.is_file()
    assert {record["url"] for record in parse_jsonl_output(urls_path.read_text(encoding="utf-8"))} == {
        "https://example.com",
        "https://example.org",
    }

    with use_archivebox_db(initialized_archive):
        archiveresults = {
            row.plugin: row for row in ArchiveResult.objects.filter(snapshot_id=snapshot["id"], plugin__in=(custom_plugin_name, "hashes"))
        }

    assert set(archiveresults) == {custom_plugin_name, "hashes"}
    assert archiveresults[custom_plugin_name].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults[custom_plugin_name].output_files["urls.jsonl"]["size"] == urls_path.stat().st_size
    assert archiveresults["hashes"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults["hashes"].output_files["hashes.json"]["size"] == hashes_path.stat().st_size


def test_extract_preserves_snapshot_count(archive_with_extractors):
    """Extract queues work without creating duplicate snapshots."""
    initialized_archive = archive_with_extractors
    env = cli_env(PLUGINS="wget,title")

    create_result = run_archivebox_cmd(
        ["snapshot", "create", "https://archivebox.io/tests/"],
        cwd=initialized_archive,
        env=env,
        check=True,
    )
    snapshot = next(record for record in parse_jsonl_output(create_result.stdout) if record.get("type") == "Snapshot")

    with use_archivebox_db(initialized_archive):
        count_before = Snapshot.objects.count()

    result = run_archivebox_cmd(
        ["extract", "--plugins=wget,title", snapshot["id"]],
        cwd=initialized_archive,
        env=env,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr or result.stdout

    with use_archivebox_db(initialized_archive):
        count_after = Snapshot.objects.count()
        archiveresults = {row.plugin: row for row in ArchiveResult.objects.filter(snapshot_id=snapshot["id"], plugin__in=("wget", "title"))}

    assert count_after == count_before
    records = parse_jsonl_output(result.stdout)
    result_records = {
        record["plugin"]: record
        for record in records
        if record.get("type") == "ArchiveResult"
        and record.get("snapshot_id") == snapshot["id"]
        and record.get("plugin") in {"wget", "title"}
    }
    assert set(result_records) == {"wget", "title"}, records
    assert result_records["title"]["status"] == ArchiveResult.StatusChoices.SUCCEEDED
    assert result_records["title"]["output_str"] == "ArchiveBox Test Page"
    assert result_records["wget"]["status"] == ArchiveResult.StatusChoices.SUCCEEDED
    assert result_records["wget"]["output_str"] == "wget/archivebox.io/tests/index.html"
    snapshot_dir = find_snapshot_dir(initialized_archive, snapshot["id"])
    assert snapshot_dir is not None
    title_path = snapshot_dir / "title" / "title.txt"
    wget_path = snapshot_dir / "wget" / "archivebox.io" / "tests" / "index.html"
    warc_files = list((snapshot_dir / "wget" / "warc").glob("*.warc.gz"))
    assert title_path.is_file()
    assert wget_path.is_file()
    assert warc_files
    assert title_path.read_text(encoding="utf-8").strip() == "ArchiveBox Test Page"
    assert "ArchiveBox Test Page" in wget_path.read_text(encoding="utf-8")
    assert archiveresults["title"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults["title"].output_str == "ArchiveBox Test Page"
    assert archiveresults["title"].output_files["title.txt"]["size"] == title_path.stat().st_size
    assert archiveresults["wget"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert archiveresults["wget"].output_str == "wget/archivebox.io/tests/index.html"
    assert archiveresults["wget"].output_files["archivebox.io/tests/index.html"]["size"] == wget_path.stat().st_size


@pytest.mark.parametrize("queued", [False, True])
def test_extract_respects_worker_disabled_plugin(initialized_archive, recursive_test_site, queued):
    from archivebox.plugins.discovery import get_plugin_catalog

    plugin = next(p for p in get_plugin_catalog().values() if {"text/html", "application/warc"}.issubset(p.config.output_mimetypes))
    name, key = plugin.name, plugin.enabled_key
    # A targeted retry can select a plugin outside the default set, but
    # an explicit worker opt-out still wins over the saved Machine value.
    run_archivebox_cmd(["config", "--set", f"{key}=True"], cwd=initialized_archive, check=True)
    env = cli_env({key: "False"}, PLUGINS=name)
    created = run_archivebox_cmd(
        ["snapshot", "create", recursive_test_site["root_url"]],
        cwd=initialized_archive,
        check=True,
    )
    snapshot = next(record for record in parse_jsonl_output(created.stdout) if record.get("type") == "Snapshot")
    run_archivebox_cmd(
        ["extract", *(["--no-wait"] if queued else []), f"--plugins={name}", snapshot["id"]],
        cwd=initialized_archive,
        env=env,
        check=True,
    )
    if queued:
        with use_archivebox_db(initialized_archive):
            row = Snapshot.objects.get(pk=snapshot["id"])
            assert row.config["RETRY_PLUGINS"] == [name]
            crawl_id = str(row.crawl_id)
        run_archivebox_cmd(["run", f"--crawl-id={crawl_id}"], cwd=initialized_archive, env=env, check=True)

    # If every requested plugin was excluded, no hook should run. Falling
    # back to the full worker selection would reprocess unrelated outputs.
    with use_archivebox_db(initialized_archive):
        row = Snapshot.objects.get(pk=snapshot["id"])
        assert row.status == Snapshot.StatusChoices.SEALED
        assert not ArchiveResult.objects.filter(snapshot=row).exists()
