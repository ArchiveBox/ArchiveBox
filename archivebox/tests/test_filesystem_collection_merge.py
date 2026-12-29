"""Copy real CLI-generated snapshot directories into an independent collection."""

import hashlib
import json
import os
import shutil
import time
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from archivebox.core.models import Snapshot
from archivebox.tests.conftest import cli_env, run_archivebox_cmd, run_queued_crawls
from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


def test_relocated_existing_capture_recovers_missing_exported_metadata(initialized_archive, tmp_path_factory, recursive_test_site):
    source = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    urls = [recursive_test_site["root_url"], recursive_test_site["child_urls"][0]]
    run_archivebox_cmd(["add", *urls], cwd=source, env=env, check=True)
    run_queued_crawls(source, env)
    run_archivebox_cmd(
        [
            "shell",
            "-c",
            "from archivebox.core.models import Snapshot; snapshots=list(Snapshot.objects.order_by('timestamp')); "
            "snapshots[1].parent_snapshot=snapshots[0]; snapshots[1].save(); [s.write_index_jsonl() for s in snapshots]",
        ],
        cwd=source,
        env=env,
        check=True,
    )
    with use_archivebox_db(source):
        expected = {str(s.pk): (s.downloaded_at, s.parent_snapshot_id) for s in Snapshot.objects.all()}
        assert len(expected) == 2 and all(date for date, _ in expected.values())
    target = tmp_path_factory.mktemp("restore-missing-export-metadata")
    run_archivebox_cmd(["init", "--quick"], cwd=target, env=env, check=True)
    originals = {}
    for index in (source / "archive/users").glob("*/snapshots/*/*/*/index.jsonl"):
        records = [json.loads(line) for line in index.read_text().splitlines()]
        snapshot = next(r for r in records if r.get("type") == "Snapshot")
        originals[snapshot["id"].replace("-", "")] = dict(snapshot)
        copied = target / "archive" / index.parent.name
        shutil.copytree(index.parent, copied)
        snapshot.pop("downloaded_at", None)
        snapshot.pop("parent_snapshot_id", None)
        (copied / "index.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=target, env=env, check=True)
    with use_archivebox_db(target):
        assert all(s.downloaded_at is None and s.parent_snapshot_id is None for s in Snapshot.objects.all())
    for index in (target / "archive/users").glob("*/snapshots/*/*/*/index.jsonl"):
        records = [json.loads(line) for line in index.read_text().splitlines()]
        snapshot = next(r for r in records if r.get("type") == "Snapshot")
        original = originals[snapshot["id"].replace("-", "")]
        snapshot["downloaded_at"] = original["downloaded_at"]
        snapshot["parent_snapshot_id"] = original.get("parent_snapshot_id")
        index.write_text("".join(json.dumps(r) + "\n" for r in records))
        index.parent.rename(target / "archive" / index.parent.name)
    for attempt in range(2):
        if attempt:
            for index in (target / "archive/users").glob("*/snapshots/*/*/*/index.jsonl"):
                records = [json.loads(line) for line in index.read_text().splitlines()]
                next(r for r in records if r.get("type") == "Snapshot")["downloaded_at"] = "2000-01-01T00:00:00Z"
                index.write_text("".join(json.dumps(r) + "\n" for r in records))
                index.parent.rename(target / "archive" / index.parent.name)
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=target, env=env, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        with use_archivebox_db(target):
            assert {str(s.pk): (s.downloaded_at, s.parent_snapshot_id) for s in Snapshot.objects.all()} == expected
        assert not list((target / "archive/broken").glob("*/quarantine.json"))


@pytest.mark.parametrize("alias_kind", ["stale-internal", "foreign-internal", "external"])
def test_update_removes_only_identified_stale_legacy_snapshot_alias(initialized_archive, recursive_test_site, alias_kind):
    root = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(["add", recursive_test_site["root_url"]], cwd=root, env=env, check=True)
    run_queued_crawls(root, env)
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=root, env=env, check=True)
    with use_archivebox_db(root):
        snapshot = Snapshot.objects.get()
        sid, timestamp = snapshot.pk, snapshot.timestamp
        current = Path(snapshot.output_dir)
        result_ids = set(snapshot.archiveresult_set.values_list("pk", flat=True))
    expected = {
        str(p.relative_to(current)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in current.rglob("*")
        if p.is_file() and p.name != "index.jsonl"
    }
    old_id = str(uuid.UUID(str(sid))) if alias_kind != "foreign-internal" else str(uuid.uuid4())
    alias_target = Path("users/retired-owner/snapshots/20240101/previous-domain") / old_id
    if alias_kind == "external":
        alias_target = root.parent / "external-history" / old_id
    legacy = root / "archive" / timestamp
    legacy.symlink_to(alias_target, target_is_directory=True)
    assert legacy.is_symlink() and not legacy.exists()
    for _ in range(2):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=root, env=env, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        if alias_kind == "stale-internal":
            assert not legacy.is_symlink()
        else:
            assert legacy.is_symlink() and legacy.readlink() == alias_target
        for path, digest in expected.items():
            assert hashlib.sha256((current / path).read_bytes()).hexdigest() == digest
        with use_archivebox_db(root):
            assert Snapshot.objects.count() == 1
            assert set(Snapshot.objects.get(pk=sid).archiveresult_set.values_list("pk", flat=True)) == result_ids


@pytest.mark.parametrize("different_indexes", [False, True])
def test_update_merges_legacy_payload_into_already_current_snapshot(initialized_archive, recursive_test_site, different_indexes):
    """A current DB marker must not hide a restored legacy payload directory."""
    root = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(["add", recursive_test_site["root_url"]], cwd=root, env=env, check=True)
    run_queued_crawls(root, env)
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=root, env=env, check=True)
    with use_archivebox_db(root):
        snapshot = Snapshot.objects.get()
        assert snapshot.fs_version == Snapshot._fs_current_version()
        sid, timestamp = snapshot.pk, snapshot.timestamp
        current = Path(snapshot.output_dir)
        result_ids = set(snapshot.archiveresult_set.values_list("pk", flat=True))
    original_index = (current / "index.jsonl").read_bytes()
    legacy = root / "archive" / timestamp
    current.rename(legacy)
    current.mkdir()
    (current / "index.jsonl").write_bytes(original_index)
    original_metadata_versions = {}
    if different_indexes:
        for directory, note in ((legacy, "restored source metadata"), (current, "existing destination metadata")):
            records = [json.loads(line) for line in (directory / "index.jsonl").read_text().splitlines()]
            next(record for record in records if record.get("type") == "Snapshot")["copy_variant_note"] = note
            (directory / "index.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
            raw_index = (directory / "index.jsonl").read_bytes()
            original_metadata_versions[hashlib.sha256(raw_index).hexdigest() + "-index.jsonl"] = raw_index
    (current / "destination-only.txt").write_text("Existing destination-only data must survive the restored payload merge.")
    expected = {
        str(p.relative_to(legacy)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in legacy.rglob("*")
        if p.is_file() and p.name != "index.jsonl"
    }
    assert expected
    for _ in range(2):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=root, env=env, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not legacy.exists()
        for path, digest in expected.items():
            assert hashlib.sha256((current / path).read_bytes()).hexdigest() == digest
        assert (current / "destination-only.txt").read_text() == "Existing destination-only data must survive the restored payload merge."
        with use_archivebox_db(root):
            assert Snapshot.objects.count() == 1
            snapshot = Snapshot.objects.get(pk=sid)
            assert snapshot.fs_version == Snapshot._fs_current_version()
            assert set(snapshot.archiveresult_set.values_list("pk", flat=True)) == result_ids
        assert not list((root / "archive/broken").glob("*/quarantine.json"))
        if different_indexes:
            histories = list((current / ".migration-metadata").glob("*-index.jsonl"))
            assert {path.name for path in histories} == set(original_metadata_versions)
            for history in histories:
                assert history.read_bytes() == original_metadata_versions[history.name]
                assert history.name == hashlib.sha256(history.read_bytes()).hexdigest() + "-index.jsonl"
            records = [json.loads(line) for line in (current / "index.jsonl").read_text().splitlines()]
            assert (
                next(record for record in records if record.get("type") == "Snapshot")["copy_variant_note"]
                == "existing destination metadata"
            )


@pytest.mark.parametrize("layout", ["users", "flat"])
@pytest.mark.parametrize("mode", ["--migrate-only", "--index-only"])
@pytest.mark.parametrize("timestamp", [None, "90000000000000000000000000999945"], ids=("epoch", "large-identifier"))
def test_update_imports_copied_current_snapshot_directories(
    initialized_archive,
    tmp_path_factory,
    recursive_test_site,
    layout,
    mode,
    timestamp,
):
    source = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(["add", "--tag=portable", recursive_test_site["root_url"]], cwd=source, env=env, check=True)
    run_queued_crawls(source, env)
    run_archivebox_cmd(
        [
            "shell",
            "-c",
            "from archivebox.core.models import Snapshot; s=Snapshot.objects.get(); s.notes='portable capture notes'; "
            f"s.timestamp={timestamp!r} or s.timestamp; "
            "s.config={**s.config, 'PERMISSIONS':'unlisted'}; s.save(); s.write_index_jsonl()",
        ],
        cwd=source,
        env=env,
        check=True,
    )
    indexes = list((source / "archive" / "users").glob("*/snapshots/*/*/*/index.jsonl"))
    assert len(indexes) == 1
    snapshot_dir = indexes[0].parent
    source_records = [json.loads(line) for line in indexes[0].read_text().splitlines()]
    metadata = next(record for record in source_records if record.get("type") == "Snapshot")
    source_hash = hashlib.sha256(indexes[0].read_bytes()).hexdigest()
    payloads = {
        str(p.relative_to(snapshot_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (snapshot_dir / "wget").rglob("*")
        if p.is_file()
    }
    assert payloads
    source_results = {record["id"]: record for record in source_records if record.get("type") == "ArchiveResult"}
    assert any(record["status"] == "succeeded" for record in source_results.values())
    with use_archivebox_db(source):
        source_result_ids = {str(result.id) for result in Snapshot.objects.get().archiveresult_set.all()}
    assert source_result_ids <= set(source_results)

    target = tmp_path_factory.mktemp("filesystem-merge-target")
    run_archivebox_cmd(["init", "--quick"], cwd=target, env=env, check=True)
    relative_dir = snapshot_dir.relative_to(source / "archive") if layout == "users" else Path(snapshot_dir.name)
    copied_dir = target / "archive" / relative_dir
    shutil.copytree(snapshot_dir, copied_dir)

    for _ in range(2):
        result = run_archivebox_cmd(["update", "--rescan", mode], cwd=target, env=env, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        with use_archivebox_db(target):
            assert Snapshot.objects.count() == 1, result.stdout + result.stderr
            imported = Snapshot.objects.get()
            assert str(imported.id) == metadata["id"]
            assert str(imported.crawl_id) == metadata["crawl_id"]
            assert imported.url == metadata["url"]
            assert imported.timestamp == metadata["timestamp"]
            assert imported.tags_str() == "portable"
            assert imported.status == "sealed"
            assert imported.fs_version == Snapshot._fs_current_version()
            assert imported.retry_at is None
            assert imported.notes == "portable capture notes"
            # Loopback captures remain private even when the requested scope was unlisted.
            assert imported.permissions == metadata["config"]["PERMISSIONS"] == "private"
            assert imported.created_at.isoformat() == metadata["created_at"]
            assert imported.bookmarked_at.isoformat() == metadata["bookmarked_at"]
            assert imported.downloaded_at.isoformat() == metadata["downloaded_at"]
            assert {str(result.id) for result in imported.archiveresult_set.all()} == source_result_ids
        target_indexes = list((target / "archive" / "users").glob("*/snapshots/*/*/*/index.jsonl"))
        assert len(target_indexes) == 1
        target_metadata = next(
            json.loads(line) for line in target_indexes[0].read_text().splitlines() if json.loads(line).get("type") == "Snapshot"
        )
        assert target_metadata["id"] == metadata["id"]
        assert target_metadata["tags"] == "portable"
        target_records = [json.loads(line) for line in target_indexes[0].read_text().splitlines()]
        assert set(source_results) <= {record["id"] for record in target_records if record.get("type") == "ArchiveResult"}
        for relative, checksum in payloads.items():
            assert hashlib.sha256((target_indexes[0].parent / relative).read_bytes()).hexdigest() == checksum

    assert hashlib.sha256(indexes[0].read_bytes()).hexdigest() == source_hash


def test_update_restores_copied_parent_links(initialized_archive, tmp_path_factory, recursive_test_site):
    source = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, PARSE_HTML_URLS_ENABLED="True", SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(
        ["add", "--depth=1", "--max-urls=2", "--plugins=wget,parse_html_urls", recursive_test_site["root_url"]],
        cwd=source,
        env=env,
        timeout=180,
        check=True,
    )
    run_queued_crawls(source, env)
    with use_archivebox_db(source):
        expected = {str(s.id): str(s.parent_snapshot_id) if s.parent_snapshot_id else None for s in Snapshot.objects.all()}
    assert len(expected) == 2
    assert sum(parent is not None for parent in expected.values()) == 1
    target = tmp_path_factory.mktemp("filesystem-parent-target")
    run_archivebox_cmd(["init", "--quick"], cwd=target, env=env, check=True)
    for snapshot_dir in (source / "archive" / "users").glob("*/snapshots/*/*/*"):
        shutil.copytree(snapshot_dir, target / "archive" / snapshot_dir.name)
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=target, env=env, timeout=120, check=True)
    with use_archivebox_db(target):
        actual = {str(s.id): str(s.parent_snapshot_id) if s.parent_snapshot_id else None for s in Snapshot.objects.all()}
    assert actual == expected
    for index in (target / "archive" / "users").glob("*/snapshots/*/*/*/index.jsonl"):
        record = next(json.loads(line) for line in index.read_text().splitlines() if json.loads(line).get("type") == "Snapshot")
        assert record["parent_snapshot_id"] == expected[record["id"]]


@pytest.mark.parametrize("version", ["0.9.4", Snapshot._fs_current_version()])
def test_update_repairs_hyphenated_folder_with_large_identifier(initialized_archive, recursive_test_site, version):
    source = initialized_archive
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(["add", recursive_test_site["root_url"]], cwd=source, env=env, check=True)
    run_queued_crawls(source, env)
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=source, env=env, timeout=120, check=True)
    identifier = "90000000000000000000000000999945"
    run_archivebox_cmd(
        [
            "shell",
            "-c",
            f"from archivebox.core.models import Snapshot; s=Snapshot.objects.get(); s.timestamp={identifier!r}; s.save(); s.write_index_jsonl()",
        ],
        cwd=source,
        env=env,
        check=True,
    )
    with use_archivebox_db(source):
        snapshot = Snapshot.objects.get()
        original_dir = Path(snapshot.output_dir)
        snapshot_id = snapshot.pk
        bookmarked_at = snapshot.bookmarked_at
        assert snapshot.fs_version == Snapshot._fs_current_version()
    old_dir = original_dir.with_name(str(uuid.UUID(hex=snapshot_id.hex)))
    original_dir.rename(old_dir)
    with use_archivebox_db(source):
        Snapshot.objects.filter(pk=snapshot_id).update(fs_version=version)
        snapshot = Snapshot.objects.get(pk=snapshot_id)
        snapshot.write_index_jsonl(output_dir=old_dir)
        if version == "0.9.4":
            assert Path(snapshot.output_dir) == old_dir
    payloads = {
        str(p.relative_to(old_dir)): hashlib.sha256(p.read_bytes()).hexdigest() for p in (old_dir / "wget").rglob("*") if p.is_file()
    }
    assert payloads
    run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=source, env=env, timeout=120, check=True)
    with use_archivebox_db(source):
        snapshot = Snapshot.objects.get()
        assert snapshot.pk == snapshot_id
        assert snapshot.fs_version == Snapshot._fs_current_version()
        assert snapshot.timestamp == identifier
        assert snapshot.bookmarked_at == bookmarked_at
        assert Path(snapshot.output_dir) == original_dir
    assert not old_dir.exists()
    for path, checksum in payloads.items():
        assert hashlib.sha256((original_dir / path).read_bytes()).hexdigest() == checksum


@pytest.mark.parametrize("defect", ["malformed", "missing", "conflict"])
def test_rescan_keeps_unresolved_copies_and_restores_other_unlisted_captures(initialized_archive, tmp_path, defect):
    env = cli_env(disable_extractors=True)
    urls = ["https://news.ycombinator.com/item?id=50900902", "https://www.fast.ai/posts/2026-12-09-problem-finding/"]
    run_archivebox_cmd(["add", "--index-only", *urls], cwd=initialized_archive, env=env, check=True)
    run_queued_crawls(initialized_archive, env)
    target = tmp_path / "destination"
    target.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=target, env=env, check=True)
    damaged = None
    with use_archivebox_db(initialized_archive):
        for snapshot in Snapshot.objects.all():
            snapshot.config = {**snapshot.config, "PERMISSIONS": "unlisted"}
            snapshot.save()
            snapshot.write_index_jsonl()
            copy = target / "archive" / snapshot.output_dir.name
            shutil.copytree(snapshot.output_dir, copy)
            if snapshot.url == urls[0]:
                damaged = copy
    assert damaged is not None
    index = damaged / "index.jsonl"
    if defect == "missing":
        index.unlink()
    elif defect == "malformed":
        with index.open("ab") as stream:
            stream.write(b'{"type":"Process","output":"truncated')
    else:
        records = [json.loads(line) for line in index.read_text().splitlines()]
        next(record for record in records if record.get("type") == "Snapshot")["id"] = str(uuid.uuid4())
        index.write_text("".join(json.dumps(record) + "\n" for record in records))
    expected = {p: p.read_bytes() for p in damaged.rglob("*") if p.is_file()}
    for _ in range(2):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=target, env=env)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Unresolved" in result.stdout + result.stderr
        assert damaged.is_dir()
        assert {p: p.read_bytes() for p in damaged.rglob("*") if p.is_file()} == expected
        with use_archivebox_db(target):
            imported = Snapshot.objects.get()
            assert imported.url == urls[1]
            assert imported.permissions == "unlisted"


def test_continuous_rescan_imports_and_repairs_without_requeue(initialized_archive, tmp_path_factory, recursive_test_site):
    import subprocess
    import sys

    from threading import Thread

    from django.db import connection, transaction
    from archivebox.core.rescan import continuous_rescan, scan_page
    from archivebox.machine.models import Process
    from archivebox.workers.archive_jobs import RESCAN_WORKER_TYPE

    def drain_queue():
        job = Process.objects.get(worker_type=RESCAN_WORKER_TYPE, status=Process.StatusChoices.QUEUED)
        assert job.cmd == ["manage", "rescan_snapshots", target.relative_to(initialized_archive / "archive").as_posix()]
        logfile = initialized_archive / "daemon.log"
        with logfile.open("wb") as logs:
            with subprocess.Popen(
                [sys.executable, "-m", "archivebox", "run", "--daemon", "--no-stdin"],
                cwd=initialized_archive,
                stdout=logs,
                stderr=logs,
            ) as child:
                try:
                    for _ in range(200):
                        job.refresh_from_db()
                        if job.status == Process.StatusChoices.EXITED or child.poll() is not None:
                            break
                        time.sleep(0.1)
                finally:
                    if child.poll() is None:
                        child.terminate()
        assert job.status == Process.StatusChoices.EXITED, logfile.read_text()
        assert job.exit_code == 0, (job.cmd, job.stdout, job.stderr, logfile.read_text())

    source = tmp_path_factory.mktemp("completed-crawl")
    env = cli_env(disable_extractors=True, wget=True, SEARCH_BACKEND_SONIC_ENABLED="False")
    run_archivebox_cmd(["init", "--quick"], cwd=source, env=env, check=True)
    run_archivebox_cmd(["add", "--tag=portable", recursive_test_site["root_url"]], cwd=source, env=env, check=True)
    run_queued_crawls(source, env)
    (index,) = (source / "archive/users").glob("*/snapshots/*/*/*/index.jsonl")
    records = [json.loads(line) for line in index.read_text().splitlines()]
    snapshot = next(row for row in records if row["type"] == "Snapshot")
    # Older versions of the same hook can survive in the manifest. Compare
    # to the live source rows, including their IDs and final status.
    with use_archivebox_db(source):
        results = set(Snapshot.objects.get().archiveresult_set.values_list("pk", "status"))
    assert results
    target = initialized_archive / index.parent.relative_to(source)
    shutil.copytree(index.parent, target)
    old = time.time() - 7200
    for path in (target / "index.jsonl", target):
        os.utime(path, (old, old))
    state = {}
    with use_archivebox_db(initialized_archive):
        process = Process.current()
        # Hold a real SQLite write lock. The optional scan must return
        # before we commit, leaving this connection and cursor unchanged.
        with transaction.atomic(), connection.cursor() as cursor:
            timeout = cursor.execute("PRAGMA busy_timeout").fetchone()
            cursor.execute("UPDATE machine_process SET status=status WHERE id=%s", [str(process.pk)])
            scanner = Thread(target=continuous_rescan, daemon=True)
            scanner.start()
            scanner.join(timeout=3)
            assert not scanner.is_alive()
            assert cursor.execute("PRAGMA busy_timeout").fetchone() == timeout
        assert not Process.objects.filter(worker_type=RESCAN_WORKER_TYPE).exists()
        checkpoint = json.loads((initialized_archive / "cache/storage/rescan.json").read_text())
        assert "next" in checkpoint and "cursor" not in checkpoint and "since" not in checkpoint
        # The user marker can arrive ahead of the individual snapshot
        # marker. An import must never recreate the deleted account.
        from archivebox.core.rescan import reconcile_rescan
        from archivebox.storage.cleanup import deletion_marker, write_deletion_marker

        account = target.parents[3]
        write_deletion_marker(account, deletion_marker())
        reconcile_rescan([target])
        assert not Snapshot.objects.exists()
        assert (target / "index.jsonl").read_bytes() == index.read_bytes()
        (account / "DELETED_AT.txt").unlink()
        assert scan_page(state, 20) <= 20
        assert not Snapshot.objects.exists()
        drain_queue()
        imported = Snapshot.objects.get(pk=snapshot["id"])
        assert imported.status == imported.crawl.status == "sealed"
        assert imported.retry_at is None and imported.crawl.retry_at is None
        assert imported.tags_str() == "portable"
        assert set(imported.archiveresult_set.values_list("pk", "status")) == results
        link = imported.crawl.output_dir / "snapshots" / target.parent.name / target.name
        assert link.is_symlink() and link.resolve() == target
        scan_page(state, 20)
        assert not Process.objects.filter(worker_type=RESCAN_WORKER_TYPE, status=Process.StatusChoices.QUEUED).exists()
        link.unlink()
        (target / "index.jsonl").unlink()
        os.utime(target, (old, old))
        Snapshot.objects.filter(pk=imported.pk).update(modified_at=timezone.now() - timedelta(hours=2))
        scan_page(state, 20)
        assert not link.is_symlink()
        drain_queue()
        assert link.is_symlink() and link.resolve() == target
        assert json.loads((target / "index.jsonl").read_text().splitlines()[0])["id"] == snapshot["id"]
        assert Snapshot.objects.count() == 1


def test_continuous_rescan_pages_past_symlinks_and_resumes(initialized_archive):
    from archivebox.core.rescan import SCAN_BUDGET, SCAN_INTERVAL, continuous_rescan, scan_page

    users = initialized_archive / "archive/users"
    date = users / "system/snapshots/20261228"
    domains = [f"{i}.archive.org" for i in range(50)]
    for domain in domains:
        (date / domain).mkdir(parents=True)
    # A full page of skipped entries must advance the cursor as well.
    for i in range(24):
        (users / f"z{i}").symlink_to(date.parent.parent, target_is_directory=True)

    checkpoint = initialized_archive / "cache/storage/rescan.json"
    with use_archivebox_db(initialized_archive):
        before = time.time()
        continuous_rescan()
        state = json.loads(checkpoint.read_text())
        assert state["next"] >= before + SCAN_INTERVAL
        # The legacy root now gets a turn before a deep current layout
        # can use up the page. Its single listing counts against the cap.
        assert state["next_legacy"] >= before + 3600
        assert state["cursor"] == [sorted((f"z{i}" for i in range(24)), reverse=True)[SCAN_BUDGET - 4]]
        continuous_rescan()
        assert json.loads(checkpoint.read_text()) == state
        seen = set()
        for _ in range(48):
            used = scan_page(state, SCAN_BUDGET)
            assert 0 < used <= SCAN_BUDGET
            if "cursor" not in state:
                break
            state = json.loads(json.dumps(state))
            cursor = tuple(state["cursor"])
            assert cursor not in seen
            seen.add(cursor)
        assert "cursor" not in state and "since" in state
        assert len(seen) >= len(domains) * 2 // SCAN_BUDGET
        assert all(key[0] == "system" for key in seen)
        assert (86400 // SCAN_INTERVAL + 1) * SCAN_BUDGET <= 1000


def test_continuous_rescan_discards_evicted_directories(initialized_archive):
    from archivebox.core.rescan import scan_page

    date = initialized_archive / "archive/users/system/snapshots/20261228"
    for i in range(12):
        domain = date / f"{i:02}.archive.org"
        domain.mkdir(parents=True)
        for _ in range(10):
            (domain / uuid.uuid4().hex).mkdir()

    state, listings = {}, {}
    with use_archivebox_db(initialized_archive):
        for _ in range(12):
            assert scan_page(state, 20, listings) <= 20
            # A sync client can evict the directory between ticks. Only
            # the current branch should survive.
            assert len(listings) <= 4
            if "cursor" not in state:
                break
            domain = date / state["cursor"][2]
            shutil.rmtree(domain)
        # The last removal is visible on the following page.
        assert scan_page(state, 20, listings) <= 20
        assert not listings and "cursor" not in state


def test_continuous_rescan_mixed_archive_directories(initialized_archive):
    from archivebox.core.rescan import scan_page, rescan_paths, reconcile_rescan
    from archivebox.machine.models import Process
    from archivebox.workers.archive_jobs import MIGRATE_WORKER_TYPE, RESCAN_WORKER_TYPE, archive_job_progress

    archive = initialized_archive / "archive"
    legacy = archive / "1710000000"
    legacy.mkdir()
    record = {"timestamp": legacy.name, "url": "https://archivebox.io/", "title": "ArchiveBox", "history": {}}
    (legacy / "index.json").write_text(json.dumps(record))
    payload = legacy / "singlefile.html"
    payload.write_text(record["title"])
    # The scanner should reuse one bounded listing over several ticks,
    # including when the modern tree completes between legacy batches.
    for number in range(1, 8):
        (archive / str(1710000000 + number)).mkdir()
    unrelated = archive / "1710000001"
    (unrelated / "notes.txt").write_text(record["url"])
    with use_archivebox_db(initialized_archive):
        Process.current()
        state = {}
        listings = {}
        for tick in range(5):
            assert scan_page(state, 20, listings) <= 20
            if tick == 0:
                assert len(listings[archive][0]) == 5
            if "jobs" in state:
                break
        job = Process.objects.get(pk=state["jobs"][MIGRATE_WORKER_TYPE], worker_type=MIGRATE_WORKER_TYPE)
        assert job.cmd[2:] == [legacy.name]
        reconcile_rescan(rescan_paths(job.cmd[2:]))
        imported = Snapshot.objects.get(timestamp=legacy.name)
        assert imported.url == record["url"] and not legacy.exists()
        root = imported.output_dir
        assert (root / payload.name).read_text() == record["title"]
        assert (unrelated / "notes.txt").read_text() == record["url"]
        assert imported.retry_at is None and imported.crawl.retry_at is None
        duplicate = root.parents[2] / "20240101" / root.parent.name / root.name
        shutil.copytree(root, duplicate)
        wrong = duplicate.with_name("f" * 32)
        wrong.mkdir()
        (wrong / "index.jsonl").write_bytes(b"bad metadata")
        hidden = root / "notes.txt"
        hidden.write_text("preserve this")
        # A duplicate can repair a missing file, but a broken sibling
        # must remain intact even if it fails earlier in the same batch.
        (root / payload.name).unlink()
        old = time.time() - 7200
        for path in (duplicate / "index.jsonl", duplicate, root / "index.jsonl", root):
            os.utime(path, (old, old))
        Snapshot.objects.filter(pk=imported.pk).update(modified_at=timezone.now() - timedelta(hours=2))
        found = []
        for _ in range(3):
            state.pop("jobs", None)
            assert scan_page(state, 20, listings) <= 20
            if "jobs" in state:
                found.extend(rescan_paths(Process.objects.get(pk=state["jobs"][RESCAN_WORKER_TYPE]).cmd[2:]))
            if "cursor" not in state:
                break
        assert wrong in found and duplicate in found
        # Both batches use the same command. Their Process types must still
        # produce independent rows, even when discovery spans several pages.
        queues = {row["label"]: row for row in archive_job_progress()}
        for label, total in (("Upgrading storage", 1), ("Reading changes from disk", len(found))):
            assert queues[label]["queued"]
            assert (queues[label]["done"], queues[label]["total"]) == (0, total)
        with pytest.raises(ValueError, match="1 snapshot"):
            reconcile_rescan(found)
        assert Snapshot.objects.count() == 1
        assert (wrong / "index.jsonl").read_bytes() == b"bad metadata"
        assert not duplicate.exists() and (root / payload.name).read_text() == record["title"]
        assert hidden.read_text() == "preserve this"
