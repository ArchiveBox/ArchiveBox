"""Explicit maintenance must count retained bytes without inventing capture results."""

import hashlib
import json
from pathlib import Path

import pytest

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.tests.conftest import cli_env, run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


def test_rescan_resumes_known_partial_migration_destination(initialized_archive):
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="https://example.com/partial-migration", status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status="sealed", retry_at=None)
        Snapshot.objects.filter(pk=snapshot.pk).update(fs_version="0.8.0")
        old = snapshot.get_storage_path_for_version("0.8.0")
        new = snapshot.get_storage_path_for_version()
        old.mkdir(parents=True)
        new.mkdir(parents=True, exist_ok=True)
        (old / "original.bin").write_bytes(b"original source evidence")
        (new / "retained.bin").write_bytes(b"pre-existing destination evidence")
        snapshot_id = snapshot.pk

    for _ in range(2):
        result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=initialized_archive, env=cli_env(disable_extractors=True))
        assert result.returncode == 0, result.stdout + result.stderr
        assert not old.exists()
        assert (new / "original.bin").read_bytes() == b"original source evidence"
        assert (new / "retained.bin").read_bytes() == b"pre-existing destination evidence"
        with use_archivebox_db(initialized_archive):
            assert Snapshot.objects.get(pk=snapshot_id).fs_version == Snapshot.filesystem.current
            assert not ArchiveResult.objects.filter(snapshot_id=snapshot_id).exists()


def test_failed_file_copy_never_publishes_partial_output(initialized_archive):
    import resource
    import stat
    import subprocess
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="https://example.com/interrupted-copy", status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status="sealed", retry_at=None)
        Snapshot.objects.filter(pk=snapshot.pk).update(fs_version="0.8.0")
        old = snapshot.get_storage_path_for_version("0.8.0")
        new = snapshot.get_storage_path_for_version()
        old.mkdir(parents=True)
        new.mkdir(parents=True, exist_ok=True)
        snapshot_id, timestamp = snapshot.pk, snapshot.timestamp
    # A maximal filename also exercises bounded staging names. A real kernel
    # file-size limit forces a mid-copy write failure without replacing any IO.
    name = "x" * 255
    payload = b"preserved evidence\x00" * (2 * 1024 * 1024)
    (old / name).write_bytes(payload)
    (old / name).chmod(0o444)
    args = ["update", "--migrate-only", "--filter-type", "timestamp", timestamp]
    env = cli_env(disable_extractors=True)

    def limit_file_size():
        resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))

    result = subprocess.run(
        ["archivebox", *args],
        cwd=initialized_archive,
        env=env,
        preexec_fn=limit_file_size,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "File too large" in result.stdout + result.stderr
    assert not (new / name).exists()
    assert (old / name).read_bytes() == payload
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.get(pk=snapshot_id).fs_version == "0.8.0"
    result = run_archivebox_cmd(args, cwd=initialized_archive, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (new / name).read_bytes() == payload
    assert stat.S_IMODE((new / name).stat().st_mode) == 0o444
    assert not old.exists()


def test_filesystem_migration_with_a_live_server(archivebox_daemon_server):
    from archivebox.crawls.locks import crawl_lifecycle_lock
    from archivebox.crawls.models import Crawl
    from archivebox.storage.workers import upload_claim

    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite")
    workers = ("worker_uvicorn", "worker_runner")
    before = server.wait_for_workers(workers)
    with use_archivebox_db(server.data_dir):
        crawl = Crawl.objects.create(urls="https://archivebox.io/", status="sealed", retry_at=None)
        stale = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="sealed", retry_at=None)
        current = Snapshot.objects.create(crawl=crawl, url="https://github.com/ArchiveBox/ArchiveBox", status="sealed", retry_at=None)
        Snapshot.objects.filter(pk=stale.pk).update(fs_version="0.8.0")
        stale.refresh_from_db()
        old = stale.get_storage_path_for_version("0.8.0")
        new = stale.get_storage_path_for_version()
        old.mkdir(parents=True, exist_ok=True)
        payload = Path(__file__).read_bytes()
        (old / Path(__file__).name).write_bytes(payload)
    for args in (["update", "--rescan"], ["update", "--rescan", "--migrate-only"]):
        result = run_archivebox_cmd(args, cwd=server.data_dir, env=server.env)
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Stop the local ArchiveBox server" in result.stdout + result.stderr
    result = run_archivebox_cmd(
        ["update", "--migrate-only", "--filter-type", "exact", current.url],
        cwd=server.data_dir,
        env=server.env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(server.data_dir):
        stale.refresh_from_db()
        current.refresh_from_db()
        assert stale.fs_version == "0.8.0"
        assert current.fs_version == Snapshot.filesystem.current
        assert stale.status == current.status == "sealed"
        assert stale.retry_at is current.retry_at is None
        for claim in (crawl_lifecycle_lock(str(crawl.pk)), upload_claim(stale)):
            with claim:
                result = run_archivebox_cmd(["update", "--migrate-only"], cwd=server.data_dir, env=server.env, check=True)
                assert "Deferred: 1" in result.stdout
                stale.refresh_from_db()
                assert stale.fs_version == "0.8.0" and stale.retry_at is None
                assert (old / Path(__file__).name).read_bytes() == payload

        result = run_archivebox_cmd(["update"], cwd=server.data_dir, env=server.env, check=True)
        assert "Filesystem migrations completed: 1" in result.stdout
        stale.refresh_from_db()
        assert stale.fs_version == Snapshot.filesystem.current
        assert stale.status == "sealed" and stale.retry_at is None
        assert (new / Path(__file__).name).read_bytes() == payload and not old.exists()
    after = server.wait_for_workers(workers)
    assert all(after[name]["pid"] == before[name]["pid"] for name in workers)


def test_maintenance_batch_does_not_duplicate_large_crawl_url_list(initialized_archive):
    import tracemalloc
    from archivebox.cli.archivebox_update import process_all_db_snapshots
    from archivebox.crawls.models import Crawl

    urls = "\n".join(f"https://example.com/legacy-collection/{i:06d}" for i in range(25000))
    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls=urls, status="sealed", retry_at=None)
        ids = []
        for i in range(32):
            snapshot = Snapshot.objects.create(
                crawl=crawl,
                url=f"https://example.com/legacy-collection/{i:06d}",
                fs_version="0.8.0",
                status="sealed",
                retry_at=None,
            )
            ids.append(snapshot.pk)
        tracemalloc.start()
        try:
            stats = process_all_db_snapshots(batch_size=32)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # A scan may load one crawl, but must not replicate its entire URL
        # list into every snapshot in a page. This is an allocation bound,
        # independent of the machine's speed or Python's baseline RSS.
        assert peak < 4 * len(urls), f"maintenance allocated {peak:,} bytes for {len(urls):,} bytes of shared crawl URLs"
        assert stats["migrated"] == 32
        assert (
            Snapshot.objects.filter(pk__in=ids, fs_version=Snapshot.filesystem.current, status="sealed", retry_at__isnull=True).count()
            == 32
        )
        assert Crawl.objects.get(pk=crawl.pk).urls == urls


def test_rescan_skips_known_unfinished_snapshots_without_changing_them(initialized_archive):
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="https://example.com/not-captured")
        snapshot = Snapshot.objects.create(
            url=crawl.urls,
            crawl=crawl,
            status="queued",
            retry_at=None,
            fs_version=Snapshot.filesystem.current,
        )
        snapshot.output_dir.mkdir(parents=True, exist_ok=True)
        snapshot.write_index_jsonl()
        snapshot_id = snapshot.pk
        index = snapshot.output_dir / "index.jsonl"
        original_index = index.read_bytes()
        original_row = Snapshot.objects.filter(pk=snapshot_id).values().get()

    result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=initialized_archive, env=cli_env(disable_extractors=True))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skipped: 1" in result.stdout
    assert "Errors: 0" in result.stdout
    assert index.read_bytes() == original_index
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.filter(pk=snapshot_id).values().get() == original_row
        assert not ArchiveResult.objects.filter(snapshot_id=snapshot_id).exists()


def test_filtered_migration_reports_conflict_and_preserves_both_files(initialized_archive):
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="https://example.com/conflict", status="sealed", retry_at=None)
        snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status="sealed", retry_at=None, fs_version="0.8.0")
        old_dir = snapshot.get_storage_path_for_version("0.8.0")
        new_dir = snapshot.get_storage_path_for_version()
        for directory, content in ((old_dir, b"original evidence"), (new_dir, b"different evidence")):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "payload.bin").write_bytes(content)
        snapshot_id, timestamp = snapshot.pk, snapshot.timestamp

    for _ in range(2):
        result = run_archivebox_cmd(
            ["update", "--migrate-only", "--filter-type", "timestamp", timestamp],
            cwd=initialized_archive,
            env=cli_env(disable_extractors=True),
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "overwrite a different output" in result.stdout + result.stderr
        assert (old_dir / "payload.bin").read_bytes() == b"original evidence"
        assert (new_dir / "payload.bin").read_bytes() == b"different evidence"
        with use_archivebox_db(initialized_archive):
            assert Snapshot.objects.get(pk=snapshot_id).fs_version == "0.8.0"


@pytest.mark.parametrize("filtered", [True, False])
def test_rescan_counts_resultless_payload_without_recapture(initialized_archive, filtered):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.crawls.models import Crawl

    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(
            urls="https://archivebox.io/tests/preserved-payload",
            created_by_id=get_or_create_system_user_pk(),
            status="sealed",
        )
        selected = Snapshot.objects.create(
            url=crawl.urls,
            crawl=crawl,
            status="sealed",
            retry_at=None,
            fs_version=Snapshot.filesystem.current,
        )
        other = Snapshot.objects.create(
            url="https://archivebox.io/tests/unselected-payload",
            crawl=crawl,
            status="sealed",
            retry_at=None,
            fs_version=Snapshot.filesystem.current,
        )
        for snapshot in (selected, other):
            snapshot.output_dir.mkdir(parents=True, exist_ok=True)
            snapshot.write_index_jsonl()
        selected_id, other_id = selected.pk, other.pk
        selected_dir, other_dir = selected.output_dir, other.output_dir
        timestamp = selected.timestamp
        other_modified = other.modified_at

    payload = (Path(__file__).parent / "fixtures/bablosoft-lazy-image/work-1.png").read_bytes()
    (selected_dir / "screenshot.png").write_bytes(payload)
    article = b"<html><title>Preserved capture</title><body>Existing archived content.</body></html>"
    (selected_dir / "output.html").write_bytes(article)
    (selected_dir / "index.html").write_text("<html>Generated archive navigation, not captured output.</html>")
    (selected_dir / ".DS_Store").write_bytes(b"not captured output")
    (other_dir / "untouched.txt").write_bytes(b"other snapshot")
    (selected_dir / "outside-link").symlink_to(other_dir / "untouched.txt")
    expected_size = len(payload) + len(article)
    before_hash = hashlib.sha256(payload).hexdigest()
    args = ["update", "--rescan", "--migrate-only"]
    if filtered:
        args.extend(["--filter-type", "timestamp", timestamp])
    prior_modified = None

    for _ in range(2):
        result = run_archivebox_cmd(args, cwd=initialized_archive, env=cli_env(disable_extractors=True), timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        with use_archivebox_db(initialized_archive):
            refreshed = Snapshot.objects.get(pk=selected_id)
            assert refreshed.output_size == expected_size
            assert refreshed.status == "sealed"
            assert refreshed.retry_at is None
            assert refreshed.downloaded_at is None
            assert not ArchiveResult.objects.filter(snapshot_id=selected_id).exists()
            if prior_modified is not None:
                assert refreshed.modified_at == prior_modified
            prior_modified = refreshed.modified_at
            untouched = Snapshot.objects.get(pk=other_id)
            assert untouched.status == "sealed" and untouched.retry_at is None
            assert not ArchiveResult.objects.filter(snapshot_id=other_id).exists()
            if filtered:
                assert untouched.output_size == 0
                assert untouched.modified_at == other_modified
            else:
                assert untouched.output_size == len(b"other snapshot")
        assert hashlib.sha256((selected_dir / "screenshot.png").read_bytes()).hexdigest() == before_hash
        assert (selected_dir / "output.html").read_bytes() == article
        assert (other_dir / "untouched.txt").read_bytes() == b"other snapshot"
        records = [json.loads(line) for line in (selected_dir / "index.jsonl").read_text().splitlines()]
        assert next(record for record in records if record["type"] == "Snapshot")["output_size"] == expected_size
        assert not any(record["type"] == "ArchiveResult" for record in records)


def test_update_reconciles_known_manifests_without_capturing(initialized_archive):
    from archivebox.crawls.models import Crawl

    urls = ("https://archivebox.io/", "https://github.com/ArchiveBox/ArchiveBox", "https://docs.archivebox.io/")
    indexes = []
    with use_archivebox_db(initialized_archive):
        for url in urls:
            crawl = Crawl.objects.create(urls=url, status="sealed", retry_at=None)
            row = Snapshot.objects.create(crawl=crawl, url=url, status="sealed", retry_at=None)
            row.output_dir.mkdir(parents=True, exist_ok=True)
            (row.output_dir / Path(__file__).name).write_bytes(Path(__file__).read_bytes())
            article = row.output_dir / "readability" / "article.txt"
            article.parent.mkdir()
            article.write_text(Path(__file__).read_text())
            indexes.append(row.output_dir / "index.jsonl")
            indexes[-1].unlink(missing_ok=True)

    empty = run_archivebox_cmd(["update", "--unused", "-f", "query"], cwd=initialized_archive)
    assert empty.returncode == 2 and "Provide a nonempty query" in empty.stderr
    assert not any(path.exists() for path in indexes)
    run_archivebox_cmd(["update", "--overwrite", "--methods=all", "-f", "exact", *urls[:2]], cwd=initialized_archive, check=True)
    assert [path.exists() for path in indexes] == [True, True, False]
    # The same pass can now index the registered files. A second pass must
    # see the existing search entries and leave the capture history alone.
    import sqlite3

    env = cli_env(PLUGINS="search_backend_sqlite", SEARCH_BACKEND_ENGINE="sqlite", SEARCH_BACKEND_SQLITE_ENABLED="True")
    for count in (3, 0):
        result = run_archivebox_cmd(["update", "--unused"], cwd=initialized_archive, env=env, check=True)
        assert f"Completed update jobs: {count}" in result.stdout, result.stdout + result.stderr
    with sqlite3.connect(initialized_archive / "search.sqlite3") as db:
        assert {url for (url,) in db.execute("SELECT url FROM search_index")} == set(urls)
    for url, path in zip(urls, indexes, strict=True):
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert [r["url"] for r in records if r["type"] == "Snapshot"] == [url]
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.filter(status="sealed", retry_at=None, url__in=urls).count() == len(urls)
        assert not ArchiveResult.objects.exists()
