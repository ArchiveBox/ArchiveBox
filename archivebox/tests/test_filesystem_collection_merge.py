"""Copy real CLI-generated snapshot directories into an independent collection."""

import hashlib
import json
import shutil
import uuid
from pathlib import Path

import pytest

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
