#!/usr/bin/env python3
"""
Comprehensive tests for archivebox update command.
Verify update drains old dirs, reconciles DB, and queues snapshots.
"""

import pytest
import shutil
import signal
import json
import sqlite3
import subprocess
import sys
import uuid
from textwrap import dedent

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.config import CONSTANTS
from archivebox.tests.conftest import run_queued_crawls, run_archivebox_cmd, cli_env

from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("smart,command", [(False, "update"), (True, "update"), (False, "search"), (True, "list")])
def test_update_folder_filter_scopes_maintenance_and_search(initialized_archive, smart, command, free_tcp_port_factory):
    env = cli_env(disable_extractors=True, SEARCH_BACKEND_SONIC_PORT=str(free_tcp_port_factory()))
    selected_url = "https://example.com/selected-folder"
    excluded_url = "https://example.com/other-folder"
    run_archivebox_cmd(["add", "--index-only", selected_url, excluded_url], env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    folder_args = ["folder", "create", "Selected"]
    if smart:
        folder_args.extend(["--rules", json.dumps({"field": "url", "lookup": "icontains", "value": "selected-folder"})])
    created = run_archivebox_cmd(folder_args, env=env, check=True)
    folder_id = json.loads(created.stdout.strip())["id"]
    with use_archivebox_db(initialized_archive):
        selected = Snapshot.objects.get(url=selected_url)
        excluded = Snapshot.objects.get(url=excluded_url)
        selected_id, excluded_id = selected.pk, excluded.pk
        excluded_modified_at = excluded.modified_at
        for snapshot in (selected, excluded):
            content = snapshot.output_dir / "dom" / "output.html"
            content.parent.mkdir(parents=True, exist_ok=True)
            content.write_text("<html><body>foldermaintenanceuniquetext</body></html>")
    if not smart:
        run_archivebox_cmd(["folder", "move-snapshots", str(selected_id), "--destination-id", folder_id], env=env, check=True)
    args = ["update", "--folder-id", folder_id]
    migrated = run_archivebox_cmd([*args, "--migrate-only"], env=env, check=True)
    assert "Found 1 matching snapshots" in migrated.stdout
    search_env = {**env, "PLUGINS": "search_backend_sqlite", "SEARCH_BACKEND_ENGINE": "sqlite"}
    index_args = [*args, "--index-only"] if command == "update" else [command, "--reindex", "--folder-id", folder_id]
    result = run_archivebox_cmd(index_args, env=search_env, check=True)
    assert "Search Reindex Complete" in result.stdout
    with sqlite3.connect(initialized_archive / "search.sqlite3") as conn:
        assert conn.execute("SELECT snapshot_id FROM search_index WHERE search_index MATCH 'foldermaintenanceuniquetext'").fetchall() == [
            (str(selected_id),),
        ]
    run_archivebox_cmd([*args, "--rescan"], env=env, check=True)
    restarted = run_archivebox_cmd(args, env=env, check=True)
    assert "Found 1 matching snapshots" in restarted.stdout
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.get(pk=selected_id).status == "sealed"
        assert Snapshot.objects.get(pk=excluded_id).modified_at == excluded_modified_at
        assert not ArchiveResult.objects.filter(snapshot_id=excluded_id).exists()


def test_merged_capture_can_rebuild_destination_search_index(initialized_archive, tmp_path):
    """A source's successful search hook does not mean the destination is indexed (#1915)."""
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(["add", "--index-only", "https://example.com/portable-search"], env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get()
        snapshot_id = snapshot.pk
        relative_path = snapshot.output_dir.relative_to(initialized_archive)
        content = snapshot.output_dir / "dom" / "output.html"
    content.parent.mkdir(parents=True, exist_ok=True)
    content.write_text("<html><body>portablemergeuniquetext</body></html>")
    search_env = {**env, "PLUGINS": "search_backend_sqlite", "SEARCH_BACKEND_ENGINE": "sqlite"}
    run_archivebox_cmd(["update", "--index-only"], env=search_env, check=True)
    with sqlite3.connect(initialized_archive / "search.sqlite3") as conn:
        assert conn.execute("SELECT snapshot_id FROM search_index WHERE search_index MATCH 'portablemergeuniquetext'").fetchall() == [
            (str(snapshot_id),),
        ]
    with use_archivebox_db(initialized_archive):
        source = Snapshot.objects.get(pk=snapshot_id)
        assert source.status == "sealed"
        assert source.downloaded_at is not None
        downloaded_at = source.downloaded_at
        source_result = source.archiveresult_set.get(plugin="search_backend_sqlite")
        assert source_result.status == "succeeded"
        result_id = source_result.pk
        source_metadata = source.to_json()

    destination = tmp_path / "destination"
    destination.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=destination, env=env, check=True)
    shutil.copytree(initialized_archive / "archive", destination / "archive", dirs_exist_ok=True, symlinks=True)
    with use_archivebox_db(destination):
        from archivebox.personas.models import Persona

        destination_persona = Persona.find_named(source_metadata["persona_name"])
        assert destination_persona is not None
        destination_persona_id = str(destination_persona.pk)
        destination_persona_config = dict(destination_persona.config)
    expected_metadata = {**source_metadata, "persona_id": destination_persona_id}
    # Repeat discovery before indexing, to ensure a retry cannot reinstate the
    # source's completed search state or trigger a capture.
    for _ in range(2):
        run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=destination, env=env, check=True)
        assert not (destination / "search.sqlite3").exists()
        with use_archivebox_db(destination):
            assert Snapshot.objects.get(pk=snapshot_id).to_json() == expected_metadata
            assert Persona.objects.get(pk=destination_persona_id).config == destination_persona_config
    run_archivebox_cmd(["update", "--index-only"], cwd=destination, env=search_env, check=True)
    assert (destination / "search.sqlite3").is_file()
    with sqlite3.connect(destination / "search.sqlite3") as conn:
        assert conn.execute("SELECT snapshot_id FROM search_index WHERE search_index MATCH 'portablemergeuniquetext'").fetchall() == [
            (str(snapshot_id),),
        ]
    with use_archivebox_db(destination):
        imported = Snapshot.objects.get(pk=snapshot_id)
        assert imported.downloaded_at == downloaded_at
        assert imported.status == "sealed"
        assert imported.retry_at is None
        result = imported.archiveresult_set.get(plugin="search_backend_sqlite")
        assert result.pk == result_id
        assert result.status == "succeeded"
        indexed_at = result.modified_at
    # Later rescans and search backfills must not rerun a completed local index.
    run_archivebox_cmd(["update", "--rescan", "--index-only"], cwd=destination, env=search_env, check=True)
    with use_archivebox_db(destination):
        assert ArchiveResult.objects.get(pk=result_id).modified_at == indexed_at
    assert (destination / relative_path / "dom" / "output.html").read_bytes() == content.read_bytes()


def test_rescan_recovers_already_migrated_idless_result(initialized_archive, tmp_path):
    """Repair collections already migrated by versions affected by #1899."""
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(["add", "--index-only", "https://example.com/legacy-result"], env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get(url="https://example.com/legacy-result")
        snapshot.write_index_jsonl()
        output_dir = snapshot.output_dir
        snapshot_id = snapshot.pk
    payload = b"<html>Recovered after a previous migration</html>"
    (output_dir / "singlefile.html").write_bytes(payload)
    with (output_dir / "index.jsonl").open("a") as index:
        index.write(
            json.dumps(
                {
                    "type": "ArchiveResult",
                    "snapshot_id": str(snapshot_id),
                    "plugin": "singlefile",
                    "hook_name": "",
                    "status": "succeeded",
                    "output_str": "singlefile.html",
                    "start_ts": "2021-03-07T23:56:16-08:00",
                },
            )
            + "\n",
        )
    result_id = None
    for expected in ("Repaired: 1", "Unchanged: 1"):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], env=env, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert expected in result.stdout
        with use_archivebox_db(initialized_archive):
            archived = ArchiveResult.objects.get(snapshot_id=snapshot_id, plugin="singlefile")
            assert archived.status == "succeeded"
            assert archived.output_size == len(payload)
            assert archived.output_files
            assert archived.snapshot.output_size == len(payload)
            if result_id is not None:
                assert archived.pk == result_id
            result_id = archived.pk
        assert (output_dir / "singlefile.html").read_bytes() == payload


def test_rescan_imports_current_layout_and_is_idempotent(initialized_archive, tmp_path):
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(["add", "--index-only", "https://example.com/rescan"], cwd=initialized_archive, env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    run_archivebox_cmd(["update", "--migrate-only"], cwd=initialized_archive, env=env, check=True)
    with use_archivebox_db(initialized_archive):
        original = Snapshot.objects.get(url="https://example.com/rescan")
        original.title = "Imported snapshot"
        original.save()
        original.crawl.tags_str = "removed-on-source"
        original.crawl.save(update_fields=["tags_str"])
        original.save_tags(["portable", "review"])
        output = original.output_dir / "singlefile" / "singlefile.html"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("<html><title>Portable archive fixture</title></html>")
        result = ArchiveResult.objects.create(
            snapshot=original,
            plugin="singlefile",
            hook_name="on_Snapshot__singlefile",
            status="succeeded",
            output_str="singlefile/singlefile.html",
        )
        result.update_output_metadata_from_filesystem(full_scan=True)
        result.refresh_from_db()
        expected_result = (result.pk, result.created_at, result.modified_at, result.output_files, result.output_size)
        original.refresh_from_db()
        original.write_index_jsonl()
        index = original.output_dir / "index.jsonl"
        historical = {**result.to_json(), "id": uuid.uuid4().hex, "notes": "Original\u0085title\u2028and\u2029description"}
        historical_line = json.dumps(historical, ensure_ascii=False) + "\n"
        # #1915: portable captures may come from a collection with a dangling
        # Process.binary_id. Historical execution evidence must remain readable
        # without recreating that broken runtime foreign key in the destination.
        orphaned_process = {"type": "Process", "id": uuid.uuid4().hex, "binary_id": uuid.uuid4().hex}
        index.write_text(json.dumps(orphaned_process) + "\n" + historical_line + index.read_text())
        snapshot_id = original.pk
        original_fields = (original.crawl_id, original.created_at, original.modified_at, original.bookmarked_at, original.timestamp)
        original.crawl.refresh_from_db()
        crawl_dates = (original.crawl.created_at, original.crawl.modified_at)
        relative_path = original.output_dir.relative_to(initialized_archive)

    destination = tmp_path / "destination"
    destination.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=destination, env=env, check=True)
    shutil.copytree(initialized_archive / "archive", destination / "archive", dirs_exist_ok=True, symlinks=True)
    result = run_archivebox_cmd(["update", "--migrate-only", "--index-only"], cwd=destination, env=env, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(destination):
        assert not Snapshot.objects.filter(pk=snapshot_id).exists()

    for expected in ("Imported: 1", "Unchanged: 1"):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=destination, env=env, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        assert expected in result.stdout
        with use_archivebox_db(destination):
            imported = Snapshot.objects.get(pk=snapshot_id)
            assert imported.title == "Imported snapshot"
            assert set(imported.tags.values_list("name", flat=True)) == {"portable", "review"}
            assert imported.status == "sealed"
            assert imported.output_dir.relative_to(CONSTANTS.DATA_DIR) == relative_path
            assert (destination / relative_path / "index.jsonl").is_file()
            assert historical_line in (destination / relative_path / "index.jsonl").read_text()
            assert (
                imported.crawl_id,
                imported.created_at,
                imported.modified_at,
                imported.bookmarked_at,
                imported.timestamp,
            ) == original_fields
            assert (imported.crawl.created_at, imported.crawl.modified_at) == crawl_dates
            assert Snapshot.objects.count() == 1
            imported_result = imported.archiveresult_set.get()
            assert imported_result.process_id is None
            from django.db import connection

            connection.check_constraints()
            assert (
                imported_result.pk,
                imported_result.created_at,
                imported_result.modified_at,
                imported_result.output_files,
                imported_result.output_size,
            ) == expected_result
            assert (destination / relative_path / "singlefile" / "singlefile.html").read_text() == output.read_text()

    # A later rescan repairs files/results, but must not replay an imported
    # tag after a destination user has deliberately removed it (#1626).
    with use_archivebox_db(destination):
        Snapshot.objects.get(pk=snapshot_id).save_tags(["portable"])
    result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=destination, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(destination):
        assert set(Snapshot.objects.get(pk=snapshot_id).tags.values_list("name", flat=True)) == {"portable"}

    copied_index = destination / relative_path / "index.jsonl"
    records = [json.loads(line) for line in copied_index.read_text().split("\n") if line.strip()]
    for record in records:
        if record.get("type") == "Snapshot":
            record["url"] = "https://example.com/conflicting-identity"
    conflicting_bytes = "\n".join(json.dumps(record) for record in records) + "\n"
    copied_index.write_text(conflicting_bytes)
    result = run_archivebox_cmd(["update", "--rescan"], cwd=destination, env=env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "conflicting identity" in result.stdout
    assert copied_index.read_text() == conflicting_bytes
    with use_archivebox_db(destination):
        assert Snapshot.objects.get(pk=snapshot_id).url == "https://example.com/rescan"


@pytest.mark.parametrize("reverse", [False, True])
def test_rescan_resumes_after_real_interrupt_in_requested_order(initialized_archive, tmp_path, reverse):
    env = cli_env(disable_extractors=True)
    urls = [f"https://example.com/rescan-interrupt/{number}" for number in range(30)]
    run_archivebox_cmd(["add", "--index-only", *urls], cwd=initialized_archive, env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    run_archivebox_cmd(["update", "--migrate-only"], cwd=initialized_archive, env=env, check=True)
    with use_archivebox_db(initialized_archive):
        originals = list(Snapshot.objects.order_by("id" if reverse else "-id"))
        expected = [(snapshot.pk, snapshot.created_at, snapshot.crawl_id) for snapshot in originals]
        for snapshot in originals:
            snapshot.write_index_jsonl()
    destination = tmp_path / "destination"
    destination.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=destination, env=env, check=True)
    shutil.copytree(initialized_archive / "archive", destination / "archive", dirs_exist_ok=True, symlinks=True)
    args = ["update", "--rescan", *(["--reverse"] if reverse else [])]

    def imported_rows():
        with use_archivebox_db(destination):
            return list(Snapshot.objects.order_by("id" if reverse else "-id").values_list("pk", "created_at", "crawl_id"))

    # Redirected progress can omit per-directory messages. Observe the return
    # after the real import and metadata updates, not the CLI's final summary.
    checkpoint = dedent("""
        import sys

        from archivebox.cli import main

        def after_import(frame, event, outcome):
            if (
                event == "return"
                and frame.f_code.co_name == "_reconcile_directory"
                and frame.f_globals.get("__name__") == "archivebox.core.rescan"
                and outcome == "Imported"
            ):
                sys.setprofile(None)
                print("RESCAN_IMPORT_COMMITTED", flush=True)
                sys.stdin.read(1)

        sys.setprofile(after_import)
        main()
    """)
    process = subprocess.Popen(
        [sys.executable, "-c", checkpoint, *args],
        cwd=destination,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        interrupted = False
        assert process.stdout is not None
        for line in process.stdout:
            if line == "RESCAN_IMPORT_COMMITTED\n":
                # A separate database connection must see the complete row
                # before the interrupt; the child cannot advance meanwhile.
                assert imported_rows() == expected[:1]
                process.send_signal(signal.SIGINT)
                interrupted = True
                break
        stdout, stderr = process.communicate(timeout=60)
        assert interrupted and process.returncode == 130, stdout + stderr
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=60)
    assert imported_rows() == expected[:1]
    result = run_archivebox_cmd(args, cwd=destination, env=env, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert imported_rows() == expected


def test_update_records_rejected_migration_exit_code(initialized_archive):
    from archivebox.machine.models import Process

    result = run_archivebox_cmd(["update", "--migrate-only", "--rescan", "--resume", "0"], cwd=initialized_archive)
    assert result.returncode == 2
    assert "--rescan cannot be combined with --resume" in result.stderr
    with use_archivebox_db(initialized_archive):
        command = Process.objects.get(process_type=Process.TypeChoices.UPDATE)
        assert command.status == Process.StatusChoices.EXITED
        assert command.exit_code == result.returncode


def test_update_runs_successfully_on_empty_archive(initialized_archive):
    """Test that update runs without error on empty archive."""
    result = run_archivebox_cmd(
        ["update"],
        timeout=120,
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "Filesystem migrations remain lazy" in output
    assert "Phase 1" not in output
    assert "Phase 2" not in output

    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.count() == 0


def test_update_reconciles_existing_snapshots(initialized_archive):
    """Test that update command reconciles existing snapshots."""
    env = cli_env(disable_extractors=True)

    # Add a snapshot (index-only for faster test)
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        env=env,
    )
    run_queued_crawls(initialized_archive, env)

    # Run update - should reconcile and queue
    result = run_archivebox_cmd(
        ["update"],
        env=env,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Filesystem migrations remain lazy" in output
    assert "Updated DB rows:" not in output

    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.filter(url="https://example.com", status="sealed").count() == 1


def test_update_specific_snapshot_by_filter(initialized_archive):
    """Test updating specific snapshot using filter."""
    env = cli_env(disable_extractors=True)

    # Add multiple snapshots
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        env=env,
        timeout=90,
    )
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.org"],
        env=env,
        timeout=90,
    )
    run_queued_crawls(initialized_archive, env)

    # Update with filter pattern (uses filter_patterns argument)
    result = run_archivebox_cmd(
        ["update", "--filter-type=substring", "example.com"],
        env=env,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Processing filtered snapshots from database" in output
    assert "Found 1 matching snapshots" in output

    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.filter(url="https://example.com", status="sealed").count() == 1
        assert Snapshot.objects.filter(url="https://example.org", status="sealed").count() == 1


def test_update_preserves_snapshot_count(initialized_archive):
    """Test that update doesn't change snapshot count."""
    env = cli_env(disable_extractors=True)

    # Add snapshots
    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        env=env,
        timeout=90,
    )
    run_queued_crawls(initialized_archive, env)

    # Count before update
    with use_archivebox_db(initialized_archive):
        count_before = Snapshot.objects.count()

    assert count_before == 1

    # Run update (should reconcile + queue, not create new snapshots)
    run_archivebox_cmd(
        ["update"],
        env=env,
        timeout=120,
        check=True,
    )

    # Count after update
    with use_archivebox_db(initialized_archive):
        count_after = Snapshot.objects.count()

    # Snapshot count should remain the same
    assert count_after == count_before


def test_update_seals_migrated_snapshots(initialized_archive):
    """Test that migrate-only update reconciles snapshots without search backfill."""
    env = cli_env(disable_extractors=True)

    run_archivebox_cmd(
        ["add", "--index-only", "--depth=0", "https://example.com"],
        env=env,
        timeout=90,
    )
    run_queued_crawls(initialized_archive, env)

    # Run the documented upgrade path without scheduling normal maintenance jobs.
    result = run_archivebox_cmd(
        ["update", "--migrate-only"],
        env=env,
        timeout=120,
    )

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Phase 2: Selecting database snapshots with stale filesystem versions" in output
    assert "Reindexing" not in output

    # Check that snapshot remains archived instead of being queued for a full re-crawl.
    with use_archivebox_db(initialized_archive):
        status = Snapshot.objects.values_list("status", flat=True).get()

    assert status == "sealed"


@pytest.mark.parametrize("captured", [False, True])
def test_index_only_distinguishes_uncaptured_metadata_from_missing_archive(
    initialized_archive,
    recursive_test_site,
    captured,
    free_tcp_port_factory,
):
    url = recursive_test_site["root_url"]
    env = cli_env(disable_extractors=True, SEARCH_BACKEND_SONIC_PORT=str(free_tcp_port_factory()))
    if captured:
        # The worker honors SAVE_WGET=False even when the crawl selects wget.
        # Create a real capture before removing it, then run update with
        # extraction disabled just as for the metadata-only case.
        result = run_archivebox_cmd(["add", "--plugins=wget", url], cwd=initialized_archive, env={**env, "SAVE_WGET": "True"}, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        created = run_archivebox_cmd(["snapshot", "create", url], cwd=initialized_archive, env=env, check=True)
        sealed = run_archivebox_cmd(
            ["snapshot", "update", "--status=sealed"],
            cwd=initialized_archive,
            env=env,
            input=created.stdout,
        )
        assert sealed.returncode == 0, sealed.stdout + sealed.stderr
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get(url=url)
        directory = snapshot.output_dir
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        if captured:
            assert snapshot.downloaded_at is not None
            assert snapshot.archiveresult_set.filter(plugin="wget", status="succeeded").exists()
            directory.rename(directory.with_name(directory.name + ".removed"))
        else:
            assert snapshot.downloaded_at is None
            assert not snapshot.archiveresult_set.exists()
        assert not directory.exists()
    result = run_archivebox_cmd(["update", "--index-only"], cwd=initialized_archive, env=env, timeout=120)
    if captured:
        assert result.returncode != 0
        assert "Missing snapshot directory" in result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
