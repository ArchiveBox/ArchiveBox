# ci-runner: hosted
# The live title recapture must fit alongside the storage worker without
# competing for the memory reserve shared by the NAS runners.
import hashlib
import os
from pathlib import Path

import pytest
from django.core.files.storage import storages

from archivebox.config.constants import CONSTANTS
from archivebox.storage.backends import archive_storage
from archivebox.storage.models import File


@pytest.fixture
def bucket(settings, tmp_path):
    root = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": root}},
    }
    return root


@pytest.mark.django_db(transaction=True)
def test_upload_rechecks_same_size_edit_with_restored_mtime(snapshot, bucket):
    from django_filesystem_migrations.storage import fingerprint
    from django_filesystem_migrations.uploads import upload_file

    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"Title")
    info = path.stat()
    saved = (info.st_size, info.st_ctime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    path.write_bytes(b"TITLE")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    digest = upload_file(archive_storage(), name, fingerprint(path.stat()), None, saved_hash=saved)
    assert (bucket / name).read_bytes() == b"TITLE"
    assert digest == hashlib.sha256(b"TITLE").hexdigest()


@pytest.mark.django_db(transaction=True)
def test_upload_resumes_completed_replacement_without_rewriting(snapshot, bucket):
    from django_filesystem_migrations.storage import fingerprint
    from django_filesystem_migrations.uploads import upload_file

    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    storage = archive_storage()
    saved = upload_file(storage, name, fingerprint(path.stat()), None)
    remote = bucket / name
    # The remote write can finish after the client disconnects, before
    # it checkpoints the file. A second PUT can time out in exactly the
    # same place forever. An open fd detects an otherwise invisible rename.
    with remote.open("rb") as original:
        assert upload_file(storage, name, fingerprint(path.stat()), None, replacement=True) == saved
        assert os.path.samestat(os.fstat(original.fileno()), remote.stat())
        path.write_text(snapshot.url.upper())
        assert upload_file(storage, name, fingerprint(path.stat()), None, replacement=True) != saved
        assert remote.read_bytes() == path.read_bytes()
        assert original.read().decode() == snapshot.url


@pytest.mark.django_db(transaction=True)
def test_index_only_reads_remote_files_without_restoring_or_rewriting(snapshot, bucket, initialized_archive):
    import json
    import sqlite3

    from archivebox.plugins.updates import run_jobs
    from archivebox.storage.maintenance import rescan_snapshot
    from archivebox.tests.conftest import _set_archivebox_config

    _set_archivebox_config(
        initialized_archive,
        "SEARCH_BACKEND_ENGINE=sqlite",
        "SEARCH_BACKEND_SQLITE_ENABLED=True",
        "SEARCH_BACKEND_SONIC_ENABLED=False",
    )
    assert snapshot.seal()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    (remote / "readability").mkdir(parents=True)
    (remote / "readability/article.txt").write_text("Clementine")
    with pytest.raises(FileNotFoundError, match="index.jsonl"):
        rescan_snapshot(snapshot, storages["archive"])
    assert not File.objects.filter(snapshot=snapshot).exists()
    # Reproduce the partial inventory created by the old manifest importer.
    article = remote / "readability/article.txt"
    File.objects.bulk_create([File(snapshot=snapshot, path=article.relative_to(bucket).as_posix(), size=article.stat().st_size)])
    # The manifest exists in the bucket but has no File row. Only an
    # explicit rescan or the uploader can publish it to other nodes.
    (remote / "index.jsonl").write_text(json.dumps(snapshot.to_json()) + "\n")
    assert run_jobs(selected, ["--index-only"]) == 1
    assert list(File.objects.filter(snapshot=snapshot).values_list("path", flat=True)) == [
        (remote / "readability/article.txt").relative_to(bucket).as_posix(),
    ]
    # Live page markers are recorded before the browser closes. They are
    # absent when a peer fetches the archived text from object storage.
    (remote / "chrome").mkdir()
    for name in ("url.txt", "target_id.txt"):
        (remote / "chrome" / name).write_text("runtime")
    rescan_snapshot(snapshot, storages["archive"])
    for name in ("url.txt", "target_id.txt"):
        (remote / "chrome" / name).unlink()
    before = selected.values().get()
    files = list(File.objects.filter(snapshot=snapshot).order_by("pk").values())
    assert len(files) == 4
    assert {row["path"].rsplit("/", 1)[1] for row in files} == {"index.jsonl", "article.txt", "url.txt", "target_id.txt"}
    assert run_jobs(selected, ["--index-only"]) == 0
    with sqlite3.connect(initialized_archive / "search.sqlite3") as db:
        assert db.execute("SELECT snapshot_id FROM search_index WHERE search_index MATCH 'clementine'").fetchall() == [(snapshot.pk.hex,)]
    # Losing an FTS row can leave its lookup entry behind. The scanner
    # must find that hole even for an import with no download timestamp.
    from archivebox.core.rescan import reconcile_plugin, scan_plugins
    from archivebox.machine.models import Process
    from archivebox.config.common import get_config

    with sqlite3.connect(initialized_archive / "search.sqlite3") as db:
        db.execute("DELETE FROM search_index")
    selected.update(downloaded_at=None)
    before["downloaded_at"] = None
    Process.current()
    scanner = {}
    assert scan_plugins(get_config(), scanner, history={}) == 1
    from archivebox.workers.filesystem_background_jobs import job_queue, filesystem_background_jobs

    job = Process.objects.get(worker_type="search_backend_sqlite")
    registered = filesystem_background_jobs()[job.worker_type]
    assert callable(registered["scan"]) and callable(registered["run"])
    row = next(row for row in job_queue.rows() if row["label"] == "Updating SQLite FTS5 index")
    assert (row["queued"], row["done"], row["total"]) == (True, 0, 1)
    assert job.cmd[-1:] == [snapshot.pk.hex]
    assert scan_plugins(get_config(), scanner, history={}) == 0
    assert Process.objects.filter(worker_type="search_backend_sqlite").count() == 1
    with sqlite3.connect(initialized_archive / "search.sqlite3") as db:
        assert not db.execute("SELECT 1 FROM search_index").fetchall()
    reconcile_plugin(("search_backend_sqlite", "--index-only"), [snapshot.pk.hex])
    with sqlite3.connect(initialized_archive / "search.sqlite3") as db:
        assert db.execute("SELECT snapshot_id FROM search_index WHERE search_index MATCH 'clementine'").fetchall() == [(snapshot.pk.hex,)]
        assert db.execute("SELECT count(*) FROM search_index_lookup").fetchone() == (1,)
    assert selected.values().get() == before
    assert list(File.objects.filter(snapshot=snapshot).order_by("pk").values()) == files
    assert not snapshot.archiveresult_set.exists()
    assert not (snapshot.output_dir / "readability/article.txt").exists()


@pytest.mark.django_db(transaction=True)
def test_article_and_metadata_cards_are_readable_before_bulk_upload(snapshot, bucket, settings):
    from django.utils import timezone

    from archivebox.core.models import ArchiveResult
    from django_filesystem_migrations.uploads import SMALL_UPLOAD_BYTES
    from archivebox.storage.workers import local_outputs, upload_capture

    settings.ARCHIVE_STORAGE_UPLOAD = True
    storage = archive_storage()
    root = snapshot.output_dir
    destination = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    # Card wrappers can render from the database on any node. Their nested
    # frames and metadata fetches need the actual files on that node too.
    inputs = {
        "readability/content.html": b"<article>The Problem With Weather Apps</article>",
        "defuddle/content.html": b"<article>How are we still getting caught in the rain?</article>",
        "chrome/navigation.json": b'{"url":"https://www.theatlantic.com/","status":200}',
        "chrome/browser.json": b'{"product":"Chrome"}',
    }
    large = root / "chrome/frame_loads.json"
    for plugin in ("readability", "defuddle", "chrome"):
        (root / plugin).mkdir(parents=True)
        files = {}
        for path, data in inputs.items():
            if path.startswith(plugin + "/"):
                (root / path).write_bytes(data)
                files[Path(path).name] = {"size": len(data)}
        if plugin == "chrome":
            large.write_bytes(b"[]" + b" " * SMALL_UPLOAD_BYTES)
            files[large.name] = {"size": large.stat().st_size}
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, status="succeeded", output_files=files)
    (root / "chrome/extra.txt").write_text(snapshot.url)
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["downloaded_at"])
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    # The same walk that schedules the UI files must still include every
    # remaining file, including large and unlisted siblings.
    (root / "responses").mkdir()
    (root / "responses/body").write_bytes(large.read_bytes())
    order = [name for name, _ in local_outputs(root, root)]
    assert all(order.index(name) < order.index("responses/body") for name in inputs)
    assert upload_capture(snapshot, storage)
    for path, data in inputs.items():
        assert (destination / path).read_bytes() == data
    assert (destination / "responses/body").read_bytes() == large.read_bytes()
    assert (destination / "index.jsonl").is_file()
    assert (destination / "chrome/extra.txt").read_text() == snapshot.url
    assert (destination / "chrome/frame_loads.json").stat().st_size == SMALL_UPLOAD_BYTES + 2


@pytest.mark.django_db(transaction=True)
def test_index_inputs_wait_for_bulk_publication(snapshot, bucket, settings, tmp_path):
    from django.utils import timezone

    from archivebox.plugins.updates import snapshot_inputs
    from archivebox.storage.backends import UploadPending
    from archivebox.storage.workers import checkpoint_path, read_checkpoint, upload_capture

    settings.ARCHIVE_STORAGE_UPLOAD = True
    storage = archive_storage()
    root = snapshot.output_dir
    destination = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    image = Path(__file__).parent / "fixtures/redirected-image/image.png"
    (root / "screenshot").mkdir(parents=True)
    (root / "screenshot/screenshot.png").write_bytes(image.read_bytes())
    (root / "title").mkdir()
    (root / "title/title.txt").write_text("ArchiveBox")
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["downloaded_at"])
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    index = "index.jsonl"
    manifest = File.objects.filter(snapshot=snapshot, path=(destination / index).relative_to(bucket).as_posix())
    scratch = tmp_path / "inputs"
    scratch.mkdir()

    # A conflicting sibling leaves an incomplete capture. Neither a catalog
    # scan nor a follower should mistake it for a published snapshot.
    blocked = destination / "title/title.txt"
    blocked.parent.mkdir(parents=True)
    blocked.with_suffix(".saved").write_text("different")
    blocked.symlink_to(blocked.with_suffix(".saved").name)
    with pytest.raises(FileExistsError):
        upload_capture(snapshot, storage)
    assert (destination / "screenshot/screenshot.png").read_bytes() == image.read_bytes()
    assert not (destination / index).exists()
    assert not File.objects.filter(snapshot=snapshot, path=blocked.relative_to(bucket).as_posix()).exists()
    assert not manifest.exists()
    assert index not in read_checkpoint(checkpoint_path(storage, snapshot))
    with pytest.raises(UploadPending):
        snapshot_inputs(snapshot, scratch, lambda name: True)
    blocked.unlink()
    assert upload_capture(snapshot, storage)
    assert manifest.get().size == (destination / index).stat().st_size
    assert index in read_checkpoint(checkpoint_path(storage, snapshot))
    root.rename(tmp_path / "writer")
    assert snapshot_inputs(snapshot, scratch, lambda name: True) == scratch
    assert (scratch / index).read_bytes() == (destination / index).read_bytes()
    assert (scratch / "title/title.txt").read_text() == "ArchiveBox"


@pytest.mark.django_db(transaction=True)
def test_rescan_commits_large_inventories_in_batches(snapshot, bucket):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.storage.maintenance import rescan_snapshot

    assert snapshot.seal()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR) / "references"
    remote.mkdir(parents=True)
    (remote.parent / "index.jsonl").write_text(snapshot.url)
    source = bucket / "notes.txt"
    source.write_text(snapshot.url)
    for number in range(1001):
        (remote / f"{number}.txt").hardlink_to(source)

    # Count commits rather than relying on the speed of the CI filesystem.
    for content in (snapshot.url, snapshot.url * 2):
        source.write_text(content)
        with CaptureQueriesContext(connection) as queries:
            rescan_snapshot(snapshot, storages["archive"])
        assert sum(query["sql"] == "COMMIT" for query in queries) >= 3
        rows = File.objects.filter(snapshot=snapshot)
        assert rows.count() == 1002
        assert rows.filter(path__endswith=".txt", size=source.stat().st_size).count() == 1001
        prefix = remote.relative_to(bucket).as_posix()
        assert dict(archive_storage().children(prefix)) == {f"{n}.txt": source.stat().st_size for n in range(1001)}


@pytest.mark.django_db
def test_remote_metadata_survives_upload_and_rescan(snapshot, bucket):
    from archivebox.storage.maintenance import update_storage

    root = snapshot.output_dir
    proof = root / "opentimestamps/hashes.json.ots"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_bytes((Path(__file__).parent / "fixtures/legacy_proofs/opentimestamps/stamp-tc1mgx85" / proof.name).read_bytes())
    result = snapshot.archiveresult_set.create(
        plugin="opentimestamps",
        status="succeeded",
        output_files={proof.name: {"size": proof.stat().st_size, "mimetype": "application/vnd.opentimestamps.ots"}},
    )
    assert snapshot.seal()
    snapshot.write_index_jsonl()
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    update_storage(selected, "upload", batch_size=1)
    files = File.objects.filter(snapshot=snapshot, archiveresult=result)
    assert files.get().mimetype == "application/vnd.opentimestamps.ots"
    files.delete()
    snapshot.archiveresult_set.filter(pk=result.pk).update(output_files={proof.name: {"size": 1, "mimetype": ""}})
    update_storage(selected, "rescan", batch_size=1)
    result.refresh_from_db()
    assert files.get().mimetype == result.output_files[proof.name]["mimetype"] == "application/vnd.opentimestamps.ots"
    assert files.get().size == result.output_files[proof.name]["size"] == proof.stat().st_size
    # Backfill on a peer with an interrupted restore must leave both
    # verified copies of the metadata alone.
    published = proof.stat().st_size
    proof.write_bytes(proof.read_bytes()[:10])
    update_storage(selected, "backfill", batch_size=1)
    result.refresh_from_db()
    assert result.output_files[proof.name]["size"] == files.get().size == published


@pytest.mark.django_db
def test_storage_update(snapshot, bucket):
    from archivebox.storage.maintenance import update_storage

    assert snapshot.seal()
    root = snapshot.output_dir
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote = bucket / prefix / "wget"
    remote.mkdir(parents=True)
    (remote.parent / "index.jsonl").write_text(snapshot.url)
    result = snapshot.archiveresult_set.create(plugin="wget", status="succeeded", output_files={"index.html": {}})
    asset = Path(__file__).resolve().parents[2] / "publicsite/assets/icon.png"
    (remote / asset.name).write_bytes(asset.read_bytes())
    (remote / "index.html").write_text(snapshot.url)
    (remote / ".persona").mkdir()
    (remote / ".persona/cookies").write_text(snapshot.url)
    local = root / "wget/index.html"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(snapshot.url.upper())
    rows = type(snapshot).objects.filter(pk=snapshot.pk)
    for _ in range(2):
        update_storage(rows, "rescan", batch_size=1)
    # Historical catalogs can contain two rows for a single object.
    key = str(prefix / "wget/index.html")
    assert File.objects.get(snapshot=snapshot, path=key).archiveresult == result
    File.objects.bulk_create([File(snapshot=snapshot, path=key, size=0)])
    update_storage(rows, "rescan", batch_size=1)
    assert File.objects.filter(snapshot=snapshot, path=key, size=(remote / "index.html").stat().st_size).count() == 2
    assert not (local.parent / asset.name).exists()
    entry = File.objects.get(snapshot=snapshot, path=str(prefix / "wget" / asset.name))
    assert entry.size == asset.stat().st_size and entry.mimetype == "image/png"
    assert not File.objects.filter(snapshot=snapshot, path__contains=".persona").exists()
    update_storage(rows, "restore", batch_size=1)
    assert (local.parent / asset.name).read_bytes() == asset.read_bytes()
    assert not (local.parent / ".persona").exists()
    assert local.read_text() == snapshot.url.upper()
    assert entry.path.name is not None
    assert storages["archive"].size(entry.path.name) == entry.size


@pytest.mark.django_db(transaction=True)
def test_snapshot_delete_batches_catalog_and_queues_every_key(snapshot, bucket):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.maintenance import rescan_snapshot
    from archivebox.machine.models import Machine, Process

    Machine.current()
    assert snapshot.seal()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR) / "attachments"
    remote.mkdir(parents=True)
    (remote.parent / "index.jsonl").write_text(snapshot.url)
    for number in range(1001):
        (remote / f"{number}.txt").write_text(snapshot.url)
    rescan_snapshot(snapshot, storages["archive"])
    pk = snapshot.pk
    with CaptureQueriesContext(connection) as queries:
        total, counts = snapshot.delete()
    assert sum(query["sql"] == "COMMIT" for query in queries) >= 4
    assert counts["storage.File"] == 1002 and total == sum(counts.values())
    assert not File.objects.filter(snapshot_id=pk).exists()
    assert Process.objects.filter(worker_type="storage-delete", status="queued").count() == 3
    assert len(list(remote.iterdir())) == 1001
    drain_deletions(storages["archive"])
    assert not list(remote.iterdir())
    assert not (remote.parent / "index.jsonl").exists()


@pytest.mark.django_db(transaction=True)
def test_snapshot_files_without_a_plugin(snapshot, bucket, client):
    from archivebox.core.models import ArchiveResult
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.maintenance import update_storage
    from archivebox.storage.workers import reconcile

    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded")
    root = snapshot.output_dir
    root.mkdir(parents=True, exist_ok=True)
    notes = root / "research notes.txt"
    notes.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    update_storage(selected, "backfill", batch_size=1)
    name = notes.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    assert File.objects.filter(snapshot=snapshot, path=name, archiveresult__isnull=True).exists()

    storage = storages["archive"]
    verified = {}
    reconcile(storage, verified)
    # A user can add files without touching the snapshot row or a manifest.
    addition = root / "references" / "reading.txt"
    addition.parent.mkdir()
    addition.write_text(snapshot.url)
    reconcile(storage, verified)
    result.delete()
    drain_deletions(storage)
    for path in (notes, addition):
        key = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
        assert File.objects.filter(snapshot=snapshot, path=key, archiveresult__isnull=True).count() == 1
        assert (bucket / key).read_bytes() == path.read_bytes()
        path.unlink()
        response = client.get(f"/{path.relative_to(root)}?raw=1", HTTP_HOST=get_snapshot_host(str(snapshot.pk)))
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == snapshot.url.encode()

    snapshot.delete()
    drain_deletions(storage)
    assert all(not (bucket / path.relative_to(CONSTANTS.ARCHIVE_DIR)).exists() for path in (notes, addition))


@pytest.mark.django_db(transaction=True)
def test_storage_environment(initialized_archive):
    from secrets import token_hex
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    env = dict(
        cli_env(),
        ARCHIVEBOX_STORAGE_PROVIDER="s3",
        ARCHIVEBOX_STORAGE_BUCKET_NAME="captures",
        ARCHIVEBOX_STORAGE_ENDPOINT_URL="https://s3.us-west-004.backblazeb2.com/",
        ARCHIVEBOX_STORAGE_LOCATION="/collection/",
        ARCHIVEBOX_STORAGE_ACCESS_KEY=token_hex(12),
        ARCHIVEBOX_STORAGE_SECRET_KEY=token_hex(24),
        ARCHIVEBOX_STORAGE_CACHE_MAX_BYTES="123456",
        ARCHIVEBOX_STORAGE_UPLOAD="true",
    )
    script = """
import os
from django.conf import settings
from django.core.files.storage import storages
from archivebox.config.common import filter_crawl_env
from archivebox.machine.models import Machine
from archivebox.storage.connection import TOKEN
from archivebox.storage.transfers import storage_domain
remote = storages['archive_remote']
assert storage_domain() == 's3.us-west-004.backblazeb2.com'
assert remote.bucket_name == 'captures' and remote.location == 'collection'
assert remote.region_name == 'us-west-004' and remote.if_none_match is False
assert remote.secret_key == os.environ['ARCHIVEBOX_STORAGE_SECRET_KEY']
assert settings.ARCHIVE_STORAGE_UPLOAD and settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES == 123456
assert not Machine.objects.filter(config__has_key=TOKEN).exists()
assert not any(key.startswith('ARCHIVEBOX_STORAGE_') for key in filter_crawl_env(os.environ))
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], env=env, cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    # A partial override must never mix credentials with a different destination.
    del env["ARCHIVEBOX_STORAGE_ACCESS_KEY"]
    result = run_archivebox_cmd(["status"], env=env, cwd=initialized_archive)
    assert result.returncode != 0 and "ARCHIVEBOX_STORAGE_ACCESS_KEY" in result.stderr
    assert env["ARCHIVEBOX_STORAGE_SECRET_KEY"] not in result.stdout + result.stderr


@pytest.mark.django_db(transaction=True)
def test_storage_requires_explicit_backend(initialized_archive):
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    env = cli_env()
    result = run_archivebox_cmd(["update", "--storage", "backfill", "--batch-size", "1", "--limit", "1"], env=env, cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    assert isinstance(result.stdout, str)
    assert "Storage backfill completed" in result.stdout
    result = run_archivebox_cmd(["update", "--storage", "rescan", "--limit", "1"], env=env, cwd=initialized_archive)
    assert result.returncode != 0
    assert isinstance(result.stderr, str) and "/admin/storage/setup/" in result.stderr
    result = run_archivebox_cmd(["update", "--storage", "upload", "--rescan"], env=env, cwd=initialized_archive)
    assert result.returncode != 0
    assert isinstance(result.stderr, str) and "Run --storage separately" in result.stderr


@pytest.mark.django_db
def test_rerun_replaces_only_successful_declared_outputs(snapshot, bucket, tmp_path, browser_runtime):
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult
    from archivebox.storage.workers import prepare_rerun, upload

    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": path.stat().st_size}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    remote = bucket / name
    prepare_rerun(snapshot)
    # Exercise a real capture between the hook timestamps. An immediate
    # in-process write can predate start_ts on a coarse filesystem clock.
    capture = tmp_path / "capture"
    capture.mkdir()
    result.start_ts = timezone.now()
    run_archivebox_cmd(
        ["oneshot", "--plugins=title", snapshot.url],
        cwd=capture,
        env=cli_env(ABXPKG_LIB_DIR=str(browser_runtime["lib_dir"]), CHROME_BINARY=str(browser_runtime["chrome_binary"])),
        check=True,
    )
    title = (capture / "title/title.txt").read_text()
    assert title.strip() == "Example Domain"
    path.write_text(title)
    result.end_ts = timezone.now()
    result.output_files = {"title.txt": {"size": path.stat().st_size}}
    result.status = "failed"
    result.save()
    with pytest.raises(FileExistsError):
        upload("snapshot", snapshot.pk)
    assert remote.read_text() == snapshot.url
    result.status = "succeeded"
    result.save()
    upload("snapshot", snapshot.pk)
    assert remote.read_text() == path.read_text()
    assert File.objects.get(snapshot=snapshot, path=name).size == path.stat().st_size
    path.write_text(title.upper())
    upload("snapshot", snapshot.pk)
    assert remote.read_text() == path.read_text() == title.upper()


@pytest.mark.django_db(transaction=True)
def test_local_deletion_needs_no_storage_worker(snapshot, settings):
    from archivebox.machine.models import Process

    assert "archive_remote" not in settings.STORAGES
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    snapshot.delete()
    assert list(path.parent.parent.iterdir()) == [path.parent.parent / "DELETED_AT.txt"]
    assert not Process.objects.filter(worker_type__in=["storage-delete", "storage-delete-local"]).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
def test_storage_delete_queued_and_scoped(snapshot, bucket, settings, expired, automatic):
    import json

    from django.utils import timezone
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.workers import upload
    from archivebox.machine.models import Process
    from archivebox.core.models import ArchiveResult

    settings.ARCHIVE_STORAGE_UPLOAD = automatic
    root = snapshot.output_dir
    path = root / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": path.stat().st_size}},
    )
    other = root / "wget/index.html"
    other.parent.mkdir(exist_ok=True)
    other.write_text(snapshot.url)
    assert snapshot.seal()
    snapshot.write_index_jsonl()
    index = root / CONSTANTS.JSONL_INDEX_FILENAME
    remote_index = bucket / index.relative_to(CONSTANTS.ARCHIVE_DIR)
    result_id = str(result.pk)
    upload("snapshot", snapshot.pk)
    assert result_id in remote_index.read_text()
    remote = bucket / path.relative_to(CONSTANTS.ARCHIVE_DIR)
    retained = bucket / other.relative_to(CONSTANTS.ARCHIVE_DIR)
    unknown = retained.with_name("unregistered.html")
    unknown.write_text(snapshot.url)
    # A later reader can publish a reference to another plugin's output.
    # Neither the local directory nor its uploaded copy can be removed
    # when the original result is deleted while that reference survives.
    reader = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="readability",
        status="succeeded",
        output_files={"title/title.txt": {"root_relative": True, "size": path.stat().st_size}},
    )
    reader.refresh_from_db()
    assert reader.output_file_path("title/title.txt") == "title/title.txt"
    result.delete()
    drain_deletions(storages["archive"])
    reader.refresh_from_db()
    assert reader.output_file_path("title/title.txt") == "title/title.txt"
    assert (path.exists(), remote.exists(), retained.exists()) == (True, True, True)
    assert remote.read_bytes() == path.read_bytes()
    reader.delete()
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": path.stat().st_size}},
    )
    result.delete()
    assert remote.exists()
    drain_deletions(storages["archive"])
    assert not remote.exists() and retained.exists()
    assert not (remote_index.parent / "DELETED_AT.txt").exists()
    assert not File.objects.filter(snapshot=snapshot, path__endswith="/title.txt").exists()
    upload("snapshot", snapshot.pk)
    assert remote_index.read_bytes() == index.read_bytes()
    records = [json.loads(line) for line in remote_index.read_text().splitlines()]
    assert not any(row.get("id") == result_id for row in records)
    if expired:
        type(snapshot).objects.filter(pk=snapshot.pk).update(delete_at=timezone.now())
        assert type(snapshot).delete_expired(backfill_missing=False) == 1
        assert not type(snapshot).objects.filter(pk=snapshot.pk).exists()
    else:
        snapshot.delete()
    assert retained.exists()
    pending = Process.objects.filter(worker_type="storage-delete", status="queued")
    assert pending.exists()
    drain_deletions(storages["archive"])
    assert not retained.exists() and unknown.exists()
    assert not pending.exists()


@pytest.mark.django_db(transaction=True)
def test_storage_migrate_remote_legacy(snapshot, bucket):
    from uuid import UUID

    from archivebox.storage.maintenance import update_storage

    assert snapshot.seal()
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    selected.update(fs_version="0.9.4")
    current = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    legacy = current.with_name(str(UUID(str(snapshot.pk))))
    remote = bucket / legacy / "title/title.txt"
    remote.parent.mkdir(parents=True)
    remote.write_text(snapshot.url)
    import click

    with pytest.raises(click.ClickException):
        update_storage(selected, "migrate", batch_size=1)
    assert remote.read_text() == snapshot.url
    assert not File.objects.filter(snapshot=snapshot).exists()
    (bucket / legacy / "index.jsonl").write_text(snapshot.url)
    for _ in range(2):
        update_storage(selected, "migrate", batch_size=1)
        snapshot.refresh_from_db()
        assert not snapshot.fs_migration_needed
        assert (snapshot.output_dir / "title/title.txt").read_text() == snapshot.url
        assert (bucket / current / "title/title.txt").read_text() == snapshot.url
        assert File.objects.filter(snapshot=snapshot, path=str(current / "title/title.txt")).count() == 1
        assert not File.objects.filter(snapshot=snapshot, path__startswith=str(legacy)).exists()
    assert not remote.exists()


@pytest.mark.django_db(transaction=True)
def test_storage_delete_requires_original_destination(snapshot, bucket, settings):
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.workers import upload

    settings.ARCHIVE_STORAGE_UPLOAD = True
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    relative = path.relative_to(CONSTANTS.ARCHIVE_DIR)
    snapshot.delete()
    other = bucket.with_name("another-archive")
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": other}},
    }
    unrelated = other / relative
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text(relative.name)
    drain_deletions(storages["archive"])
    assert unrelated.read_text() == relative.name and (bucket / relative).is_file()
    assert Process.objects.filter(worker_type="storage-delete", status="queued").exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("pending", [False, True])
def test_local_cleanup_preserves_restored_archive(snapshot, bucket, settings, tmp_path, pending):
    import shutil

    from archivebox.core.rescan import rescan_snapshots
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.workers import reconcile

    settings.ARCHIVE_STORAGE_UPLOAD = True
    storage = storages["archive"]
    root = snapshot.output_dir
    title = root / "title/title.txt"
    title.parent.mkdir(parents=True, exist_ok=True)
    title.write_text(snapshot.url)
    assert snapshot.seal()
    snapshot.write_index_jsonl()
    original_id = snapshot.pk
    reconcile(storage, {})

    # Unsealed rows are absent from the uploader's work list, but their
    # local outputs must survive until the deletion actually commits.
    type(snapshot).objects.filter(pk=original_id).request_delete()
    reconcile(storage, {})
    assert title.read_text() == snapshot.url

    # An explicit import may also happen before remote cleanup runs.
    backup = shutil.copytree(root, tmp_path / "backup")
    remote = bucket / title.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert remote.is_file()
    snapshot.delete()
    if not pending:
        drain_deletions(storage)
        assert not remote.exists()
    backup.rename(root)
    reconcile(storage, {})
    assert title.read_text() == snapshot.url
    assert not type(snapshot).objects.filter(pk=original_id).exists()
    rescan_snapshots()
    assert type(snapshot).objects.get(pk=original_id).url == snapshot.url
    drain_deletions(storage)
    assert remote.exists() == pending
    reconcile(storage, {})
    assert title.read_text() == snapshot.url


@pytest.mark.django_db(transaction=True)
def test_active_upload_defers_deletion_on_default_database(snapshot, bucket, settings):
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.workers import active_upload, upload, upload_claim

    settings.ARCHIVE_STORAGE_UPLOAD = True
    local = snapshot.output_dir / "title/title.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    remote = bucket / local.relative_to(CONSTANTS.ARCHIVE_DIR)
    key = f"core.snapshot:{snapshot.pk}"
    with upload_claim(snapshot):
        assert active_upload(key)
        snapshot.delete()
        drain_deletions(storages["archive"])
        assert remote.read_text() == snapshot.url
    assert not active_upload(key)
    pending = Process.objects.filter(worker_type="storage-delete", status="queued")
    assert pending.exists()
    drain_deletions(storages["archive"])
    assert not remote.exists()
    assert not pending.exists()


@pytest.mark.django_db(transaction=True)
def test_storage_setup(admin_client, settings):
    from django.test import Client
    from lxml.html import fromstring
    from archivebox.machine.models import Machine
    from archivebox.storage.connection import BACKENDS, TOKEN, storage_settings
    from archivebox.storage.s3 import ArchiveS3Storage
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    url = "/admin/storage/setup/"
    home = admin_client.get("/admin/", HTTP_HOST=ADMIN_TEST_HOST)
    assert home.status_code == 200
    assert home.content.count(b'href="/admin/storage/setup/"') == 1
    server = fromstring(home.content).find_class("abx-admin-server")[0]
    assert server.xpath('.//a[@href=$url]//strong[normalize-space()="Cloud Storage Setup"]', url=url)
    assert Client().get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    picker = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert picker.status_code == 200
    local_path = str(CONSTANTS.ARCHIVE_DIR).encode()
    assert CONSTANTS.ARCHIVE_DIR.is_absolute()
    assert b"Local filesystem (default)" in picker.content and local_path in picker.content
    assert set(BACKENDS) == {"local", "s3", "azure", "gcloud", "dropbox", "sftp", "ftp"}
    rclone = b'href="https://github.com/ArchiveBox/ArchiveBox/wiki/Setting-up-Storage#rclone:~:text=Existing%20rclone%20mounts"'
    assert picker.content.count(rclone) == 3
    for drive in (b"Google Drive", b"OneDrive", b"iCloud Drive"):
        assert drive in picker.content
    assert picker.content.count(b'name="provider"') == len(BACKENDS)
    for provider in BACKENDS:
        assert f'value="{provider}"'.encode() in picker.content
        page = admin_client.get(f"{url}configure/?provider={provider}", HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        guides, _, connection = page.content.partition(b"<h2>Cloud Storage Setup</h2>")
        docs = "https://django-storages.readthedocs.io/en/latest/backends/"
        if provider in ("local", "s3"):
            assert guides.count(rclone) == 3
        if provider == "s3":
            assert b"Local filesystem (default)" in page.content and local_path in page.content
            assert b"Optional" in connection.split(b'class="fields"')[0]
            assert f'href="{docs}amazon-S3.html"'.encode() in guides
            for host in ("www.backblaze.com", "developers.cloudflare.com", "docs.digitalocean.com", "docs.oracle.com", "www.scaleway.com"):
                assert f'href="https://{host}/'.encode() in guides
        elif provider != "local":
            assert f'href="{docs}{provider}.html"'.encode() in guides
        else:
            assert docs.encode() not in guides
    configure = f"{url}configure/?provider=s3"
    data = dict(
        bucket_name="archive",
        location="/captures/",
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        access_key="storage-key-id",
        secret_key="storage-secret",
        upload="on",
    )
    response = admin_client.post(configure, data, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    saved = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert b"Local filesystem (default)" not in saved.content
    assert data["secret_key"].encode() not in saved.content
    machine = Machine.current()
    machine.refresh_from_db()
    assert machine.config is not None
    assert TOKEN in machine.config
    assert data["secret_key"] not in str(machine.config)
    assert TOKEN not in CONSTANTS.CONFIG_FILE.read_text()
    config = storage_settings([machine.config], settings.SECRET_KEY)
    assert config["upload"]
    remote = storages.create_storage(config["remote"])
    assert isinstance(remote, ArchiveS3Storage)
    assert remote.location == "captures"
    assert remote.region_name == "us-west-004"
    assert remote.secret_key == data["secret_key"]
    cached = Machine.objects.get(pk=machine.pk)
    response = admin_client.post(configure, {**data, "endpoint_url": "https://s3.minio-server.example.com"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    cached.save(update_fields=["config"])
    cached.refresh_from_db()
    options = storage_settings([cached.config], settings.SECRET_KEY)["remote"]["OPTIONS"]
    assert options["endpoint_url"] == "https://s3.minio-server.example.com"
    assert "region_name" not in options
    assert "if_none_match" not in options
    # Branded S3 endpoints carry no provider information in the hostname.
    custom = {**data, "endpoint_url": "https://storage.example.org", "region_name": "us-west-004", "if_none_match": "never"}
    assert admin_client.post(configure, custom, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    machine.refresh_from_db()
    config = storage_settings([machine.config], settings.SECRET_KEY)
    assert config["remote"]["OPTIONS"]["if_none_match"] is False
    branded = storages.create_storage(config["remote"])
    assert isinstance(branded, ArchiveS3Storage)
    assert not branded.if_none_match
    response = admin_client.post(
        f"{url}configure/?provider=gcloud",
        {"bucket_name": "archive", "project_id": "archive", "credentials": "{}"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert b"valid service account key" in response.content or b"Install archivebox[storage]" in response.content
    for page in (url, configure):
        assert data["secret_key"].encode() not in admin_client.get(page, HTTP_HOST=ADMIN_TEST_HOST).content
    for endpoint, region in [
        ("http://minio:9000", "us-east-1"),
        ("http://192.168.1.10:9000", "us-east-1"),
        ("https://account.r2.cloudflarestorage.com", "auto"),
    ]:
        response = admin_client.post(
            configure,
            {**data, "endpoint_url": endpoint, "region_name": region, "addressing_style": "path"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302
        machine.refresh_from_db()
        config = storage_settings([machine.config], settings.SECRET_KEY)
        remote = storages.create_storage(config["remote"])
        assert isinstance(remote, ArchiveS3Storage)
        assert remote.endpoint_url == endpoint and remote.region_name == region
        assert vars(remote.client_config)["s3"]["addressing_style"] == "path"
    assert admin_client.post(f"{url}configure/?provider=local", {}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    machine.refresh_from_db()
    assert "remote" not in storage_settings([machine.config], settings.SECRET_KEY)


@pytest.mark.django_db(transaction=True)
def test_queued_deletion_rechecks_later_file_references(snapshot, bucket, settings):
    from archivebox.core.models import ArchiveResult
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import drain_deletions

    settings.ARCHIVE_STORAGE_UPLOAD = True
    path = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR) / "title/title.txt"
    path.parent.mkdir(parents=True)
    path.write_text(snapshot.url)
    producer = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": path.stat().st_size}},
    )
    producer.delete()
    jobs = Process.objects.filter(worker_type="storage-delete")
    assert jobs.exists()
    # A later hook can report a shared path while its removal is queued.
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="readability",
        status="succeeded",
        output_files={"title/title.txt": {"size": path.stat().st_size, "root_relative": True}},
    )
    drain_deletions(storages["archive"])
    assert jobs.values_list("status", "exit_code").get() == ("exited", 0)
    assert path.read_text() == snapshot.url


@pytest.mark.django_db(transaction=True)
def test_delete_before_backfill(snapshot, bucket, settings):
    import sys

    from django.db import connection
    from archivebox.machine.models import Machine
    from archivebox.core.models import ArchiveResult
    from archivebox.storage.cleanup import drain_deletions

    settings.ARCHIVE_STORAGE_UPLOAD = True
    root = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    file = root / "title/title.txt"
    file.parent.mkdir(parents=True)
    file.write_text(snapshot.url)
    unknown = file.with_name("uncatalogued")
    unknown.write_text(snapshot.url)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": file.stat().st_size}},
    )
    assert not File.objects.filter(snapshot=snapshot).exists()
    # A fresh CLI can have no Machine row. Registration runs real host
    # probes, and must never happen inside Django's deletion transaction.
    probes = []

    def observe_registration(frame, event, arg):
        if event == "call" and frame.f_code is Machine.current.__func__.__code__:
            probes.append(connection.in_atomic_block)

    previous = sys.getprofile()
    sys.setprofile(observe_registration)
    try:
        snapshot.delete()
    finally:
        sys.setprofile(previous)
    assert not any(probes)
    assert file.exists()
    drain_deletions(storages["archive"])
    assert not file.exists()
    assert unknown.is_file()


@pytest.mark.django_db
def test_storage_check_validates_without_saving(admin_client, django_user_model):
    from django.test import Client
    from archivebox.machine.models import Machine
    from archivebox.storage.connection import TOKEN
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    url = "/admin/storage/setup/check/?provider=s3"
    assert Client().post(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    staff = Client()
    staff.force_login(django_user_model.objects.create_user(username="storage-staff", is_staff=True))
    assert staff.post(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    secret = "private-storage-value"
    response = admin_client.post(
        url,
        {"endpoint_url": "broken", "bucket_name": "archive", "access_key": secret, "secret_key": secret},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 400
    assert response.json()["field"] == "endpoint_url"
    assert secret.encode() not in response.content
    # Let the real S3 client reject the bucket before any network I/O.
    response = admin_client.post(
        url,
        {"endpoint_url": "http://127.0.0.1:9000", "bucket_name": "invalid bucket", "access_key": secret, "secret_key": secret},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert response.json() == {"error": "Invalid bucket name.", "field": "bucket_name"}
    assert secret.encode() not in response.content
    assert not Machine.objects.filter(config__has_key=TOKEN).exists()


@pytest.mark.django_db(transaction=True)
def test_html_thumbnail_during_upload(snapshot, bucket, client):
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import upload_claim

    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    local = snapshot.output_dir / "dom/output.html"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(f"<html><body>{snapshot.url}</body></html>")
    assert snapshot.seal()
    name = local.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.get_or_create(snapshot=snapshot, path=name)
    # A peer can see the inventory before it has local bytes or a published object.
    source = local.rename(local.with_suffix(".pending"))
    host = get_snapshot_host(str(snapshot.pk))
    url = "/dom/output.html?preview=thumbnail"
    with upload_claim(snapshot):
        pending = client.get(url, HTTP_HOST=host)
        assert pending.status_code == 503
        assert pending["Retry-After"] == "2"
        assert pending["Cache-Control"] == "private, no-store"
    assert client.get(url, HTTP_HOST=host).status_code == 404
    remote = bucket / name
    remote.parent.mkdir(parents=True, exist_ok=True)
    source.rename(remote)
    response = client.get(url, HTTP_HOST=host)
    assert response.status_code == 200
    assert snapshot.url.encode() in response.content
    assert local.read_bytes() == remote.read_bytes()


@pytest.mark.django_db(transaction=True)
def test_persona_sync_stages_private_files_on_peer(snapshot, bucket, settings, client, api_headers):
    from archivebox.personas.models import Persona
    from archivebox.tests.conftest import api_client_request

    settings.ARCHIVE_STORAGE_UPLOAD = True
    payload = {"extension_persona_id": "remote-profile", "name": "remote-profile", "settings": {}}

    def sync(**files):
        response = api_client_request(client, "post", "/api/v1/personas/sync", payload={**payload, **files}, headers=api_headers)
        assert response.status_code == 200, response.content
        return Persona.objects.get(pk=response.json()["persona"]["id"])

    persona = sync(cookies_txt="# Netscape HTTP Cookie File\n", auth_json={"cookies": [], "origins": []})
    originals = {name: (persona.path / name).read_bytes() for name in ("cookies.txt", "auth.json")}
    for name in originals:
        (persona.path / name).unlink()
    crawl = snapshot.crawl
    try:
        from archivebox.config.common import get_config

        persona.config["REMOVED_PLUGIN_COOKIES_FILE"] = str(persona.path / "cookies.txt")
        persona.config["WGET_COOKIES_FILE"] = str(persona.path / "cookies.txt")
        base = get_config(crawl=crawl, persona=persona)
        base.update(persona.prepare_runtime_for_crawl(crawl))
        runtime = persona.runtime_root_for_crawl(crawl)
        assert base["WGET_COOKIES_FILE"] == str(runtime / "cookies.txt")
        for name, original in originals.items():
            assert (runtime / name).read_bytes() == original
            assert not (persona.path / name).exists()
        remote = [path.read_bytes() for path in bucket.rglob("*") if path.is_file()]
        assert len(remote) == 2
        assert all(original not in obj for original in originals.values() for obj in remote)
        persona = sync(auth_json={})
        persona.prepare_runtime_for_crawl(crawl)
        assert (runtime / "auth.json").read_text().strip() == "{}"
        assert (runtime / "cookies.txt").read_bytes() == originals["cookies.txt"]
        persona.prepare_runtime_for_crawl(crawl, use_template=False)
        assert not (runtime / "auth.json").exists()
        assert not (runtime / "cookies.txt").exists()
    finally:
        persona.cleanup_runtime_for_crawl(crawl)


@pytest.mark.django_db(transaction=True)
def test_large_source_rescan_streams_and_detects_same_size_changes(snapshot, bucket, settings):
    import tracemalloc
    from archivebox.storage.inputs import sync_sources

    settings.ARCHIVE_STORAGE_UPLOAD = True
    local = CONSTANTS.SOURCES_DIR / f"{snapshot.pk}.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    data = (snapshot.url.encode() + b"\n") * 200000
    local.write_bytes(data)
    try:
        sync_sources()
        (original,) = (bucket / "sources").glob(f"*/{local.name}")
        encrypted = original.read_bytes()
        # The source already exists on both sides. Rechecking its version
        # must not allocate another entire import on every worker thread.
        tracemalloc.start()
        try:
            sync_sources()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < local.stat().st_size
        assert list((bucket / "sources").glob(f"*/{local.name}")) == [original]
        assert original.read_bytes() == encrypted

        with local.open("r+b") as source:
            source.write(b"#")
        sync_sources()
        assert len(list((bucket / "sources").glob(f"*/{local.name}"))) == 2
        assert original.read_bytes() == encrypted
    finally:
        local.unlink(missing_ok=True)


@pytest.mark.django_db(transaction=True)
def test_source_scan_rechecks_edits_and_missing_remote_versions(snapshot, bucket, settings):
    import os
    import sys
    from archivebox.storage.inputs import sync_sources

    settings.ARCHIVE_STORAGE_UPLOAD = True
    local = CONSTANTS.SOURCES_DIR / f"{snapshot.pk}.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(snapshot.url)
    try:
        first = sync_sources()
        (original,) = (bucket / "sources").glob(f"*/{local.name}")
        # Observe real file opens so a full rehash cannot pass just
        # because it produced the same remote object name.
        opened = []
        observing = True

        def observe(event, args):
            if observing and event == "open" and args[0] == str(local):
                opened.append(args[0])

        sys.addaudithook(observe)
        try:
            previous = sync_sources(first)
            assert not opened
            # A fresh listing must win over a prior successful upload.
            original.unlink()
            previous = sync_sources(previous)
            assert opened
        finally:
            observing = False
        assert original.is_file()
        restored = original.read_bytes()
        assert restored and snapshot.url.encode() not in restored
        local.unlink()
        previous = sync_sources(previous)
        assert local.read_text() == snapshot.url
        previous = sync_sources(previous)

        # A writer can keep the same size and restore the mtime.
        info = local.stat()
        with local.open("r+b") as source:
            source.write(b"#")
        os.utime(local, ns=(info.st_atime_ns, info.st_mtime_ns))
        current = sync_sources(previous)
        assert current is not None
        assert previous is not None
        assert current[local.name] != previous[local.name]
        assert len(list((bucket / "sources").glob(f"*/{local.name}"))) == 2
        assert original.read_bytes() == restored
        assert sync_sources(current) == current
    finally:
        local.unlink(missing_ok=True)


@pytest.mark.django_db(transaction=True)
def test_sources_mirror_without_exposing_raw_urls(snapshot, bucket, settings):
    from archivebox.storage.inputs import sync_sources

    settings.ARCHIVE_STORAGE_UPLOAD = True
    local = CONSTANTS.SOURCES_DIR / "imports" / f"{snapshot.pk}.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(snapshot.url)
    link = local.with_suffix(".link")
    link.symlink_to(local)
    sync_sources()
    (remote,) = (bucket / "sources").glob(f"*/imports/{local.name}")
    assert remote.is_file() and snapshot.url.encode() not in remote.read_bytes()
    assert not remote.with_suffix(".link").exists()
    local.unlink()
    sync_sources()
    assert local.read_text() == snapshot.url
    assert link.is_symlink()
    original = remote.read_bytes()
    sync_sources()
    assert remote.read_bytes() == original


@pytest.mark.django_db(transaction=True)
def test_extension_refreshes_stale_persona_copies(snapshot, bucket, settings, client, api_headers):
    import json
    from asgiref.sync import async_to_sync
    from archivebox.workers.runner import CrawlRunner
    from archivebox.personas.models import Persona
    from archivebox.storage.inputs import sync_personas
    from archivebox.tests.conftest import api_client_request

    settings.ARCHIVE_STORAGE_UPLOAD = True
    payload = {"extension_persona_id": "rolling-profile", "name": "rolling-profile"}

    def sync(**files):
        response = api_client_request(client, "post", "/api/v1/personas/sync", payload={**payload, **files}, headers=api_headers)
        assert response.status_code == 200, response.content
        return Persona.objects.get(pk=response.json()["persona"]["id"])

    p = sync(cookies_txt="# Netscape HTTP Cookie File\n", auth_json={"cookies": [], "origins": []})
    cookies = p.path / "cookies.txt"
    auth = p.path / "auth.json"
    first = cookies.read_bytes(), auth.read_bytes()
    crawl = snapshot.crawl
    try:
        p.prepare_runtime_for_crawl(crawl)
        runtime = p.runtime_root_for_crawl(crawl)
        sync(cookies_txt="", auth_json={})
        # Another server still has both files from the previous sync.
        cookies.write_bytes(first[0])
        auth.write_bytes(first[1])
        sync_personas()
        assert cookies.read_bytes() == b""
        assert auth.read_text().strip() == "{}"
        assert (runtime / "cookies.txt").read_bytes() == first[0]
        assert (runtime / "auth.json").read_bytes() == first[1]
        # A previously loaded persona may outlive the extension request.
        cookies.write_bytes(first[0])
        auth.write_bytes(first[1])
        p.prepare_runtime_for_crawl(crawl)
        assert (runtime / "cookies.txt").read_bytes() == b""
        assert (runtime / "auth.json").read_text().strip() == "{}"

        crawl.persona = sync(auth_json={"cookies": [], "origins": []})
        crawl.save(update_fields=["persona"])
        runner = CrawlRunner(crawl)
        async_to_sync(runner.load)()
        admit = async_to_sync(runner.snapshot_service.load_snapshot_payload)
        jar = "example.com\tFALSE\t/\tTRUE\t0\tcolor\tblue\n"
        update = {"SOURCE": "archivebox-browser-extension", "cookies": [{"domain": "example.com", "name": "color", "value": "blue"}]}
        sync(cookies_txt=jar, auth_json=dict(update, origins=[{"origin": "https://example.com"}]))
        admit(str(snapshot.pk))
        assert (runtime / "cookies.txt").read_text() == jar
        state = json.loads((runtime / "auth.json").read_bytes())
        assert state["cookies"] == update["cookies"] and state["origins"] == []
        # An importer can be claimed on another node before its next persona sync.
        from archivebox.importers.models import ImporterSource
        from archivebox.importers.service import _importer_env

        source = ImporterSource.objects.create(
            name="Bookmarks",
            plugin="importers_browser",
            feed="x_bookmarks",
            persona=p,
            created_by=crawl.created_by,
        )
        cookies.write_bytes(first[0])
        auth.unlink()
        env = _importer_env(source)
        assert Path(env["COOKIES_FILE"]).read_text() == jar
        assert json.loads(Path(env["AUTH_STORAGE_FILE"]).read_bytes())["cookies"] == update["cookies"]
        before = (runtime / "cookies.txt").stat().st_mtime_ns
        sync(cookies_txt=jar, auth_json=dict(update, captured_at="2026-12-21"))
        admit(str(snapshot.pk))
        assert (runtime / "cookies.txt").stat().st_mtime_ns == before
    finally:
        p.cleanup_runtime_for_crawl(crawl)


@pytest.mark.django_db(transaction=True)
def test_persona_directory_sync(snapshot, bucket, settings, tmp_path):
    from archivebox.personas.models import Persona
    from archivebox.storage.inputs import publish_persona, sync_personas

    settings.ARCHIVE_STORAGE_UPLOAD = True
    persona = Persona.objects.create(name=f"peer-{snapshot.pk}")
    persona.ensure_dirs()
    (persona.path / "auth.json").write_text("{}")
    publish_persona(persona)
    files = {
        "chrome_profile/Default/Preferences": b'{"browser":{}}',
        "chrome_downloads/large.bin": bytes(range(256)) * 34000,
        "chrome_extensions/addon/manifest.json": b'{"manifest_version":3}',
        "chrome_extension/icons/icon.png": (Path(__file__).resolve().parents[2] / "publicsite/assets/icon.png").read_bytes(),
        "extra/.hidden": b"private persona contents",
    }
    for name, data in files.items():
        path = persona.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (persona.path / ".browser").mkdir()
    (persona.path / ".browser/owner").write_text("local")
    (persona.path / "external").symlink_to(tmp_path, target_is_directory=True)
    sync_personas()
    persona.path.rename(tmp_path / "original")
    crawl = snapshot.crawl
    try:
        persona.prepare_runtime_for_crawl(crawl)
        runtime = persona.runtime_root_for_crawl(crawl)
        for root in (persona.path, runtime):
            for name, data in files.items():
                assert (root / name).read_bytes() == data
            assert not (root / ".browser").exists()
            assert not (root / "external").is_symlink()
        assert all(files["extra/.hidden"] not in obj.read_bytes() for obj in bucket.rglob("*") if obj.is_file())
        previous = sync_personas()
        (persona.path / "extra/.hidden").unlink()
        (persona.path / "chrome_downloads/large.bin").write_bytes(b"updated")
        sync_personas(previous)
        persona.path.rename(tmp_path / "updated")
        (tmp_path / "original").rename(persona.path)
        sync_personas()
        assert not (persona.path / "extra/.hidden").exists()
        assert (persona.path / "chrome_downloads/large.bin").read_bytes() == b"updated"
        assert (persona.path / ".browser/owner").read_text() == "local"
        persona.prepare_runtime_for_snapshot(snapshot)
        peer = persona.runtime_root_for_snapshot(snapshot)
        assert (peer / "extra/.hidden").read_bytes() == files["extra/.hidden"]
        assert (peer / "chrome_downloads/large.bin").read_bytes() == files["chrome_downloads/large.bin"]
        persona.prepare_runtime_for_crawl(crawl, use_template=False)
        assert not (runtime / "extra").exists()
    finally:
        persona.cleanup_runtime_for_crawl(crawl)


@pytest.mark.django_db(transaction=True)
def test_chrome_reopens_replicated_persona(snapshot, bucket, settings, tmp_path, browser_runtime, recursive_test_site):
    from playwright.sync_api import sync_playwright
    from archivebox.importers.models import ImporterSource
    from archivebox.importers.service import _importer_env
    from archivebox.personas.models import Persona
    from archivebox.storage.inputs import sync_personas

    settings.ARCHIVE_STORAGE_UPLOAD = True
    persona = Persona.objects.create(name=f"chrome-{snapshot.pk}")
    persona.ensure_dirs()
    binary, args = str(browser_runtime["chrome_binary"]), browser_runtime["chrome_args"]
    origin = recursive_test_site["root_url"]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(persona.CHROME_USER_DATA_DIR, executable_path=binary, args=args)
        page = browser.new_page()
        page.goto(origin)
        page.evaluate("localStorage.setItem('replica', 'preserved')")
        browser.close()
    sync_personas()
    persona.path.rename(tmp_path / "original-browser")
    crawl = snapshot.crawl
    try:
        persona.prepare_runtime_for_crawl(crawl)
        runtime_profile = persona.runtime_profile_dir_for_crawl(crawl)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch_persistent_context(str(runtime_profile), executable_path=binary, args=args)
            page = browser.new_page()
            page.goto(origin)
            assert page.evaluate("localStorage.getItem('replica')") == "preserved"
            browser.close()
    finally:
        persona.cleanup_runtime_for_crawl(crawl)

    # A different peer can claim a browser import before the profile mirror
    # polls. Open the exact directory the importer passes to browser-open.
    persona.path.rename(tmp_path / "crawl-peer")
    source = ImporterSource.objects.create(
        name="Bookmarks",
        plugin="importers_browser",
        feed="x_bookmarks",
        persona=persona,
        created_by=crawl.created_by,
    )
    env = _importer_env(source)
    profile = Path(env["PERSONAS_DIR"]) / env["ACTIVE_PERSONA"] / "chrome_profile"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(str(profile), executable_path=binary, args=args)
        try:
            page = browser.new_page()
            page.goto(origin)
            assert page.evaluate("localStorage.getItem('replica')") == "preserved"
        finally:
            browser.close()


@pytest.mark.django_db(transaction=True)
def test_import_publishes_profile_before_first_peer_crawl(snapshot, bucket, settings, tmp_path):
    from archivebox.personas.importers import import_persona_from_source
    from archivebox.personas.models import Persona
    from archivebox.tests.test_ui_admin_persona import _make_profile_source

    settings.ARCHIVE_STORAGE_UPLOAD = True
    persona = Persona.objects.create(name=f"import-{snapshot.pk}")
    source = _make_profile_source(tmp_path)
    import_persona_from_source(persona, source, copy_profile=True, import_cookies=False)
    persona.path.rename(tmp_path / "imported")
    try:
        persona.prepare_runtime_for_crawl(snapshot.crawl)
        assert (persona.runtime_profile_dir_for_crawl(snapshot.crawl) / "Default/Preferences").read_text() == "{}"
    finally:
        persona.cleanup_runtime_for_crawl(snapshot.crawl)


@pytest.mark.django_db
def test_pinned_extension_build_restored_only_to_configured_collection_path(bucket, settings, tmp_path):
    from archivebox.storage.personas import sync_extensions

    settings.ARCHIVE_STORAGE_UPLOAD = True
    path = CONSTANTS.DATA_DIR / "tlsnotary-extensions" / "beta1"
    path.mkdir(parents=True)
    (path / "archivebox-build.json").write_text('{"bundles":{}}')
    (path / "manifest.json").write_text('{"manifest_version":3}')
    env = {"TLSNOTARY_EXTENSION_DIR": str(path)}
    sync_extensions(env, publish=True)
    path.rename(tmp_path / "published")
    sync_extensions({"TLSNOTARY_EXTENSION_DIR": str(tmp_path / "outside/tlsnotary-extensions/beta1")})
    assert not (tmp_path / "outside/tlsnotary-extensions").exists()
    sync_extensions(env)
    for file in (tmp_path / "published").iterdir():
        assert file.read_bytes() == (path / file.name).read_bytes()


@pytest.mark.django_db(transaction=True)
def test_failed_profile_restore_keeps_previous_template(snapshot, bucket, settings, tmp_path):
    import shutil
    from cryptography.fernet import InvalidToken
    from archivebox.personas.models import Persona
    from archivebox.storage.inputs import sync_personas

    settings.ARCHIVE_STORAGE_UPLOAD = True
    persona = Persona.objects.create(name=f"failed-{snapshot.pk}")
    persona.ensure_dirs()
    saved = persona.path / "chrome_downloads/file"
    saved.write_text("original")
    sync_personas()
    shutil.copytree(persona.path, tmp_path / "previous")
    saved.write_text("new")
    sync_personas()
    persona.path.rename(tmp_path / "new")
    (tmp_path / "previous").rename(persona.path)
    for part in bucket.rglob("part"):
        part.write_bytes(part.read_bytes()[:-4])
    with pytest.raises(InvalidToken):
        persona.prepare_runtime_for_crawl(snapshot.crawl)
    assert saved.read_text() == "original"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("version,layout", [("0.9.0", 1), ("0.9.4", 2), ("0.9.5", 0)])
def test_reconcile_missing_snapshot_index(snapshot, bucket, tmp_path, version, layout, settings):
    settings.ARCHIVE_STORAGE_UPLOAD = True
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult
    from archivebox.plugins.updates import snapshot_inputs
    from archivebox.storage.maintenance import reconcile_catalog
    from archivebox.storage.workers import upload_claim

    snapshot.fs_version = version
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["fs_version", "downloaded_at"])
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="responses", status="succeeded")
    assert snapshot.seal()
    before = type(snapshot).objects.values().get(pk=snapshot.pk)
    root = snapshot.storage_path_candidates()[layout]
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    (remote / "responses").mkdir(parents=True)
    (remote / "responses/index.jsonl").write_text(snapshot.url)
    (remote / "notes.txt").write_text(snapshot.url)
    rows = File.objects.filter(snapshot=snapshot)
    key = (remote / "responses/index.jsonl").relative_to(bucket).as_posix()
    # Old imports recorded the size at hook completion, before the final write.
    (entry,) = rows.bulk_create([File(snapshot=snapshot, archiveresult=result, path=key, size=1)])
    storage = archive_storage()
    # A plugin's index cannot stand in for the root. Do not import
    # other outputs from a partial listing while the root is absent.
    reconcile_catalog(storage)
    assert rows.get() == entry
    (remote / "index.jsonl").write_text(snapshot.url)
    with upload_claim(snapshot):
        reconcile_catalog(storage)
        assert rows.get() == entry
    reconcile_catalog(storage)
    snapshot.refresh_from_db()
    assert not snapshot.fs_migration_needed and snapshot.output_dir.name == snapshot.pk.hex
    if layout:
        assert not (remote / "responses/index.jsonl").exists()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert rows.count() == 3
    assert rows.get(pk=entry.pk).archiveresult == result
    assert rows.get(pk=entry.pk).size == (remote / "responses/index.jsonl").stat().st_size
    assert rows.get(pk=entry.pk).path.name == (remote / "responses/index.jsonl").relative_to(bucket).as_posix()
    assert rows.get(path=str((remote / "index.jsonl").relative_to(bucket))).archiveresult is None
    assert not snapshot.output_dir.exists()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert snapshot_inputs(snapshot, scratch, lambda name: name == "notes.txt") == scratch
    assert (scratch / "notes.txt").read_text() == snapshot.url
    # No orphan discovery under an already complete snapshot.
    (remote / "unrelated.txt").write_text(snapshot.url)
    reconcile_catalog(storage)
    assert rows.count() == 3
    after = type(snapshot).objects.values().get(pk=snapshot.pk)
    assert before | {"fs_version": snapshot.filesystem.current, "modified_at": snapshot.modified_at} == after


@pytest.mark.django_db(transaction=True)
def test_incomplete_restore_keeps_catalog_migration_discoverable(snapshot, bucket, settings):
    from archivebox.storage.maintenance import missing_indexes, rescan_snapshot

    settings.ARCHIVE_STORAGE_UPLOAD = True
    assert snapshot.seal()
    current = snapshot.output_dir
    snapshot.fs_version = "0.9.4"
    snapshot.save(update_fields=["fs_version"])
    remote = bucket / current.relative_to(CONSTANTS.ARCHIVE_DIR)
    (remote / "title").mkdir(parents=True)
    (remote / "title/title.txt").write_text(snapshot.url)
    (remote / "index.jsonl").write_text(snapshot.url)
    # A file blocking a directory interrupts restore after catalog writes.
    current.mkdir(parents=True, exist_ok=True)
    (current / "title").write_text("occupied")
    storage = archive_storage()
    with pytest.raises(FileExistsError):
        rescan_snapshot(snapshot, storage, migrate=True, restore=True)
    snapshot.refresh_from_db()
    rows = File.objects.filter(snapshot=snapshot)
    assert rows.count() == 2 and rows.filter(path__endswith="/index.jsonl").exists()
    assert snapshot.fs_version == "0.9.4"
    assert snapshot.pk in {row.pk for row in missing_indexes()}
    (current / "title").unlink()
    assert rescan_snapshot(snapshot, storage, migrate=True, restore=True)
    snapshot.refresh_from_db()
    assert not snapshot.fs_migration_needed
    assert (current / "title/title.txt").read_text() == snapshot.url
    assert rows.count() == 2


@pytest.mark.django_db(transaction=True)
def test_catalog_checks_old_outputs_before_empty_imports(crawl, bucket):
    from archivebox.core.models import Snapshot
    from archivebox.storage.maintenance import missing_indexes

    # Imports with no recorded outputs can surround a small block of actual
    # moves. They must still be checked for a remote manifest on every pass.
    snapshots = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://github.com/ArchiveBox/ArchiveBox/issues/{n}",
                timestamp=str(1725629932 + n),
                status=Snapshot.StatusChoices.SEALED,
                retry_at=None,
                output_size=size,
                fs_version="0.9.0",
            )
            for n, size in enumerate([0, 123, 0, 345, 0])
        ],
    )
    selected = {item.pk for item in snapshots}
    order = [item.pk for item in missing_indexes() if item.pk in selected]
    assert len(order) == len(selected) and set(order) == selected
    assert set(order[:2]) == {snapshots[1].pk, snapshots[3].pk}


@pytest.mark.django_db(transaction=True)
def test_pending_catalog_page_skips_snapshot_migrated_by_peer(snapshot, bucket, settings):
    from archivebox.storage.maintenance import missing_indexes, rescan_snapshot
    from archivebox.storage.workers import UploadBusy

    settings.ARCHIVE_STORAGE_UPLOAD = True
    snapshot.fs_version = "0.9.0"
    snapshot.save(update_fields=["fs_version"])
    assert snapshot.seal()
    stale = next(item for item in missing_indexes() if item.pk == snapshot.pk)
    old = bucket / snapshot.timestamp
    old.mkdir(parents=True)
    (old / "index.jsonl").write_text(snapshot.url)
    storage = archive_storage()
    assert rescan_snapshot(snapshot, storage, migrate=True)
    # Another node already completed this item while the rest of the
    # catalog page was processing. Reject it at claim time, before LIST.
    with pytest.raises(UploadBusy):
        rescan_snapshot(stale, storage, migrate=True)


@pytest.mark.django_db(transaction=True)
def test_catalog_recovers_legacy_capture_without_download_metadata(snapshot, bucket, settings):
    import json

    from archivebox.storage.inventory import snapshot_roots
    from archivebox.workers.filesystem_background_jobs import job_queue
    from archivebox.storage.maintenance import reconcile_catalog

    settings.ARCHIVE_STORAGE_UPLOAD = True
    snapshot.fs_version = "0.9.0"
    snapshot.save(update_fields=["fs_version"])
    assert snapshot.seal()
    assert not snapshot.downloaded_at and not snapshot.output_size
    current, dashed, _ = (path.relative_to(CONSTANTS.ARCHIVE_DIR) for path in snapshot_roots(snapshot))
    rows = File.objects.filter(snapshot=snapshot)
    storage = archive_storage()
    counts = {"done": 0, "total": 0}
    reconcile_catalog(storage, progress=counts)
    assert counts == {"done": 0, "total": 0}
    assert not job_queue.rows()
    snapshot.refresh_from_db()
    assert snapshot.fs_version == "0.9.0" and not rows.exists()

    # Only the real manifest can establish the layout on a cold peer.
    content = (json.dumps(snapshot.to_json()) + "\n").encode()
    (bucket / dashed).mkdir(parents=True)
    (bucket / dashed / "index.jsonl").write_bytes(content)
    reconcile_catalog(storage, progress=counts)
    assert counts["done"] == counts["total"] == 1 and counts["indeterminate"]
    assert not job_queue.rows()
    snapshot.refresh_from_db()
    assert snapshot.fs_version == snapshot.filesystem.current
    assert (bucket / current / "index.jsonl").read_bytes() == content
    assert not (bucket / dashed / "index.jsonl").exists()
    entry = rows.get()
    assert entry.path.name == str(current / "index.jsonl") and entry.size == len(content)
    assert not snapshot.downloaded_at and not snapshot.archiveresult_set.exists()


@pytest.mark.django_db(transaction=True)
def test_cold_backfill_uses_published_files(snapshot, bucket):
    import click
    from archivebox.core.models import ArchiveResult
    from archivebox.storage.maintenance import update_storage

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": 123}, "gone.txt": {"size": 9}},
    )
    assert snapshot.seal()
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    (remote / "title").mkdir(parents=True)
    (remote / "title/title.txt").write_text(snapshot.url)
    with pytest.raises(click.ClickException, match="index.jsonl"):
        update_storage(selected, "backfill", batch_size=1)
    assert not File.objects.filter(snapshot=snapshot).exists()
    (remote / "index.jsonl").write_text(snapshot.url)
    # Backfill never reaches out to the remote. The storage worker repairs
    # the catalog independently from the actual remote inventory.
    with pytest.raises(click.ClickException, match="index.jsonl"):
        update_storage(selected, "backfill", batch_size=1)
    from archivebox.storage.maintenance import reconcile_catalog

    for _ in range(2):
        reconcile_catalog(archive_storage())
    rows = File.objects.filter(snapshot=snapshot)
    assert rows.count() == 2
    assert rows.get(archiveresult=result).size == len(snapshot.url)
    assert rows.get(archiveresult=None).path.name == (remote / "index.jsonl").relative_to(bucket).as_posix()


@pytest.mark.django_db(transaction=True)
def test_reconcile_skips_pending_result_deletion(snapshot, bucket):
    from django.utils import timezone
    from archivebox.core.models import ArchiveResult
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.maintenance import reconcile_catalog

    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["downloaded_at"])
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_files={"title.txt": {"size": 4}})
    assert snapshot.seal()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    (remote / "title").mkdir(parents=True)
    (remote / "title/title.txt").write_text("gone")
    (remote / "index.jsonl").write_text(snapshot.url)
    result.delete()
    storage = archive_storage()
    rows = File.objects.filter(snapshot=snapshot)
    reconcile_catalog(storage)
    assert (remote / "title/title.txt").exists()
    assert not rows.exists()
    drain_deletions(storage)
    reconcile_catalog(storage)
    assert not (remote / "title/title.txt").exists()
    assert rows.get().path.name == (remote / "index.jsonl").relative_to(bucket).as_posix()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("version", ["0.7.2", "0.9.4", "0.9.5"])
def test_upload_migrates_before_registering(snapshot, bucket, version):
    from uuid import UUID
    from django.utils import timezone
    from archivebox.storage.workers import upload

    snapshot.fs_version = version
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["fs_version", "downloaded_at"])
    assert snapshot.seal()
    current = snapshot.get_storage_path_for_version()
    legacy = snapshot.output_dir if version.startswith("0.7.") else current.with_name(str(UUID(str(snapshot.pk))))
    (legacy / "title").mkdir(parents=True)
    (legacy / "title/title.txt").write_text(snapshot.url)
    (legacy / "index.json").write_text("{}")
    before = (legacy / "title/title.txt").read_bytes()
    upload("snapshot", snapshot.pk)
    snapshot.refresh_from_db()
    assert snapshot.output_dir == current and not snapshot.fs_migration_needed
    assert not (legacy / "title/title.txt").exists()
    assert not (bucket / legacy.relative_to(CONSTANTS.ARCHIVE_DIR)).exists()
    prefix = current.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert (bucket / prefix / "title/title.txt").read_bytes() == before
    assert (bucket / prefix / "index.jsonl").stat().st_size > 0
    assert set(File.objects.filter(snapshot=snapshot).values_list("path", flat=True)) == {
        str(prefix / name) for name in ("title/title.txt", "index.json", "index.jsonl")
    }


@pytest.mark.django_db(transaction=True)
def test_remote_migration_conflict_and_resume(snapshot, bucket, settings):
    from archivebox.storage.maintenance import reconcile_catalog, rescan_snapshot

    snapshot.fs_version = "0.7.2"
    snapshot.save(update_fields=["fs_version"])
    assert snapshot.seal()
    old = bucket / snapshot.timestamp
    current = bucket / snapshot.get_storage_path_for_version().relative_to(CONSTANTS.ARCHIVE_DIR)
    old.mkdir(parents=True)
    current.mkdir(parents=True)
    (old / "index.json").write_text("{}")
    (old / "content").write_text("first")
    (current / "content").write_text("other")
    storage = archive_storage()
    settings.ARCHIVE_STORAGE_UPLOAD = False
    reconcile_catalog(storage)
    assert not File.objects.filter(snapshot=snapshot).exists()
    assert (old / "content").read_text() == "first"
    with pytest.raises(ValueError, match="requires storage migration"):
        rescan_snapshot(snapshot, storage)
    settings.ARCHIVE_STORAGE_UPLOAD = True
    with pytest.raises(FileExistsError):
        rescan_snapshot(snapshot, storage, migrate=True)
    snapshot.refresh_from_db()
    assert snapshot.fs_migration_needed
    assert not File.objects.filter(snapshot=snapshot).exists()
    assert (old / "content").read_text() == "first"
    assert (current / "content").read_text() == "other"
    assert not (current / "index.json").exists()
    (current / "content").write_text("first")
    assert rescan_snapshot(snapshot, storage, migrate=True)
    assert not list(old.iterdir())
    assert (current / "content").read_text() == "first"
    assert (current / "index.json").read_text() == "{}"
    assert (current / "index.jsonl").stat().st_size
    assert File.objects.filter(snapshot=snapshot).count() == 3


@pytest.mark.django_db(transaction=True)
def test_layout_migration_preserves_published_manifest(snapshot, bucket, settings):
    import json

    from archivebox.storage.inventory import snapshot_roots
    from archivebox.storage.workers import upload_capture
    from archivebox.services.snapshot_service import run_snapshot_maintenance

    settings.ARCHIVE_STORAGE_UPLOAD = True
    snapshot.fs_version = "0.9.0"
    snapshot.save(update_fields=["fs_version"])
    assert snapshot.seal()
    roots = snapshot_roots(snapshot)
    assert len(roots) == 3
    root, dashed, _ = roots
    original = (json.dumps(snapshot.to_json()) + "\n").encode()
    for directory in (dashed, bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "index.jsonl").write_bytes(original)

    assert run_snapshot_maintenance(str(snapshot.pk))
    snapshot.refresh_from_db()
    assert snapshot.fs_version == snapshot.filesystem.current
    assert (root / "index.jsonl").read_bytes() == original
    assert upload_capture(snapshot, archive_storage())
    assert (bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR) / "index.jsonl").read_bytes() == original


@pytest.mark.django_db(transaction=True)
def test_capture_and_reimport_files(initialized_archive, browser_runtime, httpserver):
    """Exercise real producers, Chrome cleanup, registration and portable recovery."""
    import json
    import shutil
    import time
    from concurrent.futures import ThreadPoolExecutor

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.storage.inventory import saved_hashes
    from archivebox.tests.conftest import capture_snapshot_page, run_archivebox_cmd
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    root = initialized_archive

    # screenshot.json is absent from stdout. It must be visible to later hooks
    # before the final scan, alongside the explicitly reported screenshot.
    with ThreadPoolExecutor(max_workers=1) as pool:
        capture = pool.submit(capture_snapshot_page, root, httpserver, browser_runtime, depth=1, max_urls=2)
        with use_archivebox_db(root):
            live = ArchiveResult.objects.filter(
                snapshot__url=httpserver.url_for("/"),
                plugin="screenshot",
                output_files__has_keys=["screenshot.json", "screenshot.png"],
                snapshot__archiveresult__status="started",
            )
            observed = None
            while not capture.done():
                observed = live.values_list("pk", flat=True).first()
                if observed:
                    break
                time.sleep(0.1)
        url, env, _ = capture.result()
    with use_archivebox_db(root):
        snapshot = Snapshot.objects.get(url=url, status="sealed")
        assert observed and ArchiveResult.objects.filter(pk=observed, snapshot=snapshot).exists()
        # Discovery must work with the primary HTML alone. Follow the
        # article's link through normal URL admission and a second capture.
        child = Snapshot.objects.get(crawl=snapshot.crawl, depth=1, status="sealed")
        assert child.url == httpserver.url_for("/notes.html")
        assert child.created_at < snapshot.downloaded_at
        assert File.objects.filter(snapshot=child, archiveresult__plugin="screenshot").exists()
        results = ArchiveResult.objects.filter(snapshot=snapshot)
        assert results.filter(plugin="screenshot", status="succeeded").exists()
        assert results.filter(plugin="chrome", status="succeeded").exists()
        directory = next((root / "archive/users").glob(f"*/snapshots/*/*/{snapshot.pk.hex}"))
        if os.name == "posix":
            # The worker can reuse the completed hook's digest for this upload.
            hashes = dict(saved_hashes(directory, upload_results=results))
            image = directory / "screenshot/screenshot.png"
            size, cutoff, digest = hashes["screenshot/screenshot.png"]
            assert (size, digest) == (image.stat().st_size, hashlib.sha256(image.read_bytes()).hexdigest())
            assert image.stat().st_ctime_ns < cutoff
        index = directory / "index.jsonl"
        records = [json.loads(line) for line in index.read_text().split("\n") if line]
        canonical = {str(r.pk) for r in results}
        # Older hook stdout is retained before the Crawl. Compare the final
        # records by UUID so missing results cannot silently pass this check.
        saved = {r["id"]: r for r in records if r.get("type") == "ArchiveResult" and r.get("id") in canonical}
        assert saved.keys() == canonical

        # Read the real, pre-seal stdout records. The browser preview and URL
        # parsers need named files immediately. Neither should be held up
        # while the hook inventories side files or a sibling's whole tree.
        early = {}
        for record in records:
            if record.get("type") == "Crawl":
                break
            if record.get("type") == "ArchiveResult" and record.get("status") == "succeeded":
                early[record["plugin"]] = {entry["path"] for entry in record.get("output_files", [])}
        assert early["screenshot"] == {"screenshot.png"}
        assert early["dom"] == {"output.html"}
        assert len(early["responses"]) == 1
        assert early["responses"] < set(results.get(plugin="responses").output_files)
        assert "screenshot.json" in results.get(plugin="screenshot").output_files
        for result in results:
            assert saved[str(result.pk)].get("output_files", {}) == result.output_files
            if result.plugin == "chrome":
                for path, metadata in result.output_files.items():
                    file = directory / "chrome" / path.removeprefix("chrome/")
                    assert file.stat().st_size == metadata["size"]
        screenshot = results.get(plugin="screenshot", status="succeeded")
        assert screenshot.process_id
        assert File.objects.filter(snapshot=snapshot, archiveresult=screenshot, process_id=screenshot.process_id).exists()
        assert not File.objects.filter(snapshot=snapshot, archiveresult=screenshot).exclude(process_id=screenshot.process_id).exists()
        # The migration leaves existing files in place. A backfill must
        # populate the producer even if size and MIME already match.
        captured = File.objects.filter(snapshot=snapshot, archiveresult=screenshot)
        captured_ids = set(captured.values_list("pk", flat=True))
        captured.update(process_id=None)
    run_archivebox_cmd(["update", "--storage", "backfill"], cwd=root, env=env, check=True)
    with use_archivebox_db(root):
        assert set(captured.filter(process_id=screenshot.process_id).values_list("pk", flat=True)) == captured_ids

    restored = root / "restored"
    restored.mkdir()
    run_archivebox_cmd(["init", "--quick"], cwd=restored, env=env, check=True)
    shutil.copytree(root / "archive/users", restored / "archive/users", symlinks=True, dirs_exist_ok=True)
    first_pass = None
    for attempt in range(2):
        run_archivebox_cmd(["update", "--rescan", "--migrate-only"], cwd=restored, env=env, check=True)
        run_archivebox_cmd(["update", "--storage", "backfill"], cwd=restored, env=env, check=True)
        with use_archivebox_db(restored):
            results = ArchiveResult.objects.filter(snapshot_id=snapshot.pk)
            assert {str(r.pk) for r in results} == canonical
            # A fresh collection has no matching machine process. Keep the
            # original Process receipt in JSONL without inventing a local run.
            imported = results.get(pk=screenshot.pk)
            imported_files = File.objects.filter(archiveresult=imported)
            assert imported_files.count() == len(captured_ids)
            assert imported.process_id is None
            assert not imported_files.exclude(process_id=None).exists()
            restored_index = restored / index.relative_to(root)
            records = [json.loads(line) for line in restored_index.read_text().split("\n") if line]
            assert any(r.get("id") == str(screenshot.pk) and r.get("process_id") == str(screenshot.process_id) for r in records)
            assert any(r.get("type") == "Process" and r.get("id") == str(screenshot.process_id) for r in records)
            files = {
                name: (pk, size, mime)
                for name, pk, size, mime in File.objects.filter(snapshot_id=snapshot.pk).values_list("path", "pk", "size", "mimetype")
            }
            assert files
            for name, (_, size, mime) in files.items():
                assert (restored / "archive" / name).stat().st_size == size
            for result in results:
                for key, info in result.output_files.items():
                    path = result.output_file_path(key, output_file_map=result.output_files)
                    name = (directory / path).relative_to(root / "archive").as_posix()
                    if name in files:
                        assert files[name][1:] == (info["size"], info["mimetype"])
            if attempt:
                assert files == first_pass
            else:
                first_pass = files


@pytest.mark.django_db(transaction=True)
def test_account_deletion_waits_for_storage(snapshot, bucket, admin_client, admin_user, django_user_model):
    from django.core.management import call_command
    from django.urls import reverse
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.tests.conftest import ADMIN_TEST_HOST
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    Process.current()
    user = django_user_model.objects.create_user(username="archive-delete-target")
    persona = Persona.objects.create(name="Work", created_by=user)
    persona.ensure_dirs()
    profile = persona.path
    crawl = Crawl.objects.create(created_by=user, urls=snapshot.url, persona=persona)
    target = Snapshot.objects.create(crawl=crawl, url=snapshot.url, fs_version=Snapshot.filesystem.current)
    remote = bucket / target.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    crawl_root = bucket / crawl.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    crawl_root.mkdir(parents=True)
    (crawl_root / "urls.txt").write_text(snapshot.url)
    response = admin_client.post(reverse("admin:auth_user_delete", args=[user.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    job = Process.objects.get(worker_type=DELETE_WORKER_TYPE)
    call_command("delete_archive_user", user.pk, admin_user.pk, process_id=job.pk)
    marker = bucket / "users" / user.username / "DELETED_AT.txt"
    text = marker.read_text()
    Snapshot.delete_requested(drain=True)
    assert job.children.filter(worker_type="storage-delete", status="queued").exists()
    call_command("delete_archive_user", user.pk, admin_user.pk, process_id=job.pk)
    assert django_user_model.objects.filter(pk=user.pk, is_active=False).exists()
    assert not profile.exists() and (crawl_root / "urls.txt").exists()
    assert job.children.filter(worker_type="storage-delete", status="queued").count() == 3
    # A second admin request cannot bypass the first job's storage queue.
    from django.core.management.base import CommandError

    response = admin_client.post(reverse("admin:auth_user_delete", args=[user.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    duplicate = Process.objects.filter(worker_type=DELETE_WORKER_TYPE).exclude(pk=job.pk).get()
    with pytest.raises(CommandError, match="already queued"):
        call_command("delete_archive_user", user.pk, admin_user.pk, process_id=duplicate.pk)
    assert django_user_model.objects.filter(pk=user.pk, is_active=False).exists()
    drain_deletions(archive_storage())
    assert (remote / "DELETED_AT.txt").read_text() == text
    assert not (crawl_root / "urls.txt").exists()
    call_command("delete_archive_user", user.pk, admin_user.pk, process_id=job.pk)
    assert not django_user_model.objects.filter(pk=user.pk).exists()
    assert marker.read_text() == text
    assert Snapshot.objects.filter(pk=snapshot.pk).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("remote", [False, True])
def test_rescan_queues_user_deletion(request, remote, admin_user, django_user_model, recursive_test_site):
    from datetime import timedelta
    from django.core.management import call_command
    from django.utils import timezone
    from archivebox.core.models import Snapshot
    from archivebox.core.rescan import scan_page
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import deletion_marker, drain_deletions, write_deletion_marker
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    Process.current()
    root = request.getfixturevalue("bucket") if remote else CONSTANTS.ARCHIVE_DIR
    user = django_user_model.objects.create_user(username="archive-delete-target", is_active=False)
    crawl = Crawl.objects.create(created_by=user, urls=recursive_test_site["root_url"])
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, fs_version=Snapshot.filesystem.current)
    directory = CONSTANTS.USERS_DIR / user.username
    marker = root / directory.relative_to(CONSTANTS.ARCHIVE_DIR) / "DELETED_AT.txt"
    output = root / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    text = deletion_marker(timezone.now() - timedelta(hours=2))
    jobs = Process.objects.filter(worker_type=DELETE_WORKER_TYPE)
    write_deletion_marker(directory, "incomplete")
    assert scan_page({}, 20) <= 20
    assert not jobs.exists()
    marker.unlink()
    write_deletion_marker(directory, text)
    for _ in range(2):
        assert scan_page({}, 20) <= 20
    job = jobs.get()
    assert job.status == Process.StatusChoices.QUEUED
    assert job.cmd[2] == str(user.pk)
    assert snapshot.status != Snapshot.DELETING_STATE

    def run():
        job.refresh_from_db()
        call_command("delete_archive_user", *job.cmd[2:], process_id=job.pk)

    run()
    snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.DELETING_STATE
    assert snapshot.config["_DELETED_AT"] == text
    assert scan_page({}, 20) <= 20 and jobs.count() == 1
    # The other database may have drained the same snapshot first.
    write_deletion_marker(snapshot.output_dir, text)
    Snapshot.delete_requested(drain=True)
    run()
    if remote:
        drain_deletions(archive_storage())
        run()
    job.refresh_from_db()
    assert job.exit_code == 0
    assert not django_user_model.objects.filter(pk=user.pk).exists()
    assert django_user_model.objects.filter(pk=admin_user.pk).exists()
    assert not Crawl.objects.filter(pk=crawl.pk).exists()
    assert not Snapshot.objects.filter(pk=snapshot.pk).exists()
    assert marker.read_text() == (output / "DELETED_AT.txt").read_text() == text
    assert scan_page({}, 20) <= 20
    assert jobs.count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("reused", [False, True])
def test_rescan_expires_only_account_marker(request, remote, admin_user, reused):
    from django.core.exceptions import ValidationError
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.core.rescan import scan_page
    from archivebox.storage.cleanup import deletion_marker, drain_deletions, write_deletion_marker

    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import DELETE_WORKER_TYPE

    Process.current()
    root = request.getfixturevalue("bucket") if remote else CONSTANTS.ARCHIVE_DIR
    directory = CONSTANTS.USERS_DIR / (admin_user.username if reused else "archive-delete-target")
    marker = root / directory.relative_to(CONSTANTS.ARCHIVE_DIR) / "DELETED_AT.txt"
    for days in (89, 91):
        when = timezone.now() - timedelta(days=days)
        write_deletion_marker(directory, deletion_marker(when))
        if not reused:
            # Only collection of the actual file releases the username.
            with pytest.raises(ValidationError, match="DELETED_AT.txt"):
                type(admin_user).objects.create_user(username=directory.name)
        os.utime(marker, (when.timestamp(), when.timestamp()))
        # The scanner queues only the user. It never recursively deletes the directory.
        keep = marker.parent / "notes.txt"
        keep.write_text(admin_user.username)
        deletion_marker_text = marker.read_text()
        assert scan_page({}, 20) <= 20
        assert marker.read_text() == deletion_marker_text
        drain_deletions(archive_storage())
        assert marker.exists() == (days < 90)
        assert keep.read_text() == admin_user.username
        jobs = Process.objects.filter(worker_type=DELETE_WORKER_TYPE)
        assert jobs.count() == int(reused)
        if days < 90:
            marker.unlink()
            if reused:
                # Another node can collect or withdraw the file after
                # discovery. The delayed command must recheck before acting.
                from django.core.management import call_command

                job = jobs.get()
                call_command("delete_archive_user", *job.cmd[2:], process_id=job.pk)
                job.refresh_from_db()
                admin_user.refresh_from_db()
                assert job.exit_code == 0 and admin_user.is_active
                assert not marker.exists()
    if not reused:
        assert type(admin_user).objects.create_user(username=directory.name).is_active


@pytest.mark.django_db(transaction=True)
def test_persona_bulk_deletion_removes_replica_history_and_runtimes(snapshot, bucket, settings, admin_client):
    from django.urls import reverse
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona
    from archivebox.storage.cleanup import drain_deletions, register_storage_worker
    from archivebox.storage.inputs import PERSONA_FILES
    from archivebox.storage.personas import publish_profile
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    settings.ARCHIVE_STORAGE_UPLOAD = True
    register_storage_worker()
    first, second, keep = (Persona.objects.create(name=name) for name in ("Work", "Personal", "Work 2"))
    for persona in (first, second, keep):
        persona.ensure_dirs()
        (persona.path / "cookies.txt").write_text("# Netscape HTTP Cookie File\n")
        (persona.path / "auth.json").write_text('{"cookies":[]}')
        (persona.path / "chrome_downloads/page.html").write_text(snapshot.url)
        publish_profile(persona, PERSONA_FILES)
    (first.path / "cookies.txt").write_text("")
    (first.path / "chrome_downloads/page.html").write_text(snapshot.pk.hex)
    publish_profile(first, PERSONA_FILES)
    remote = bucket / "personas" / first.pk.hex
    for filename in ("cookies.txt", "profile.tar", "part"):
        assert len(list(remote.rglob(filename))) == 2
    snapshot.crawl.persona = first
    snapshot.crawl.save(update_fields=["persona"])
    first.prepare_runtime_for_crawl(snapshot.crawl)
    first.prepare_runtime_for_snapshot(snapshot)
    roots = [first.path, second.path, first.runtime_root_for_crawl(snapshot.crawl), first.runtime_root_for_snapshot(snapshot)]
    assert all((root / "auth.json").is_file() for root in roots)
    backup = first.path.parent / f".{first.pk.hex}-backup"
    backup.mkdir()
    (backup / "private").write_text(snapshot.url)
    (second.path / "external").symlink_to(keep.path, target_is_directory=True)
    response = admin_client.post(
        reverse("admin:personas_persona_changelist"),
        {"action": "delete_selected", "_selected_action": [str(first.pk), str(second.pk)], "post": "yes"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302, response.content
    snapshot.crawl.refresh_from_db()
    assert snapshot.crawl.persona_id is None
    assert not Persona.objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert remote.exists()
    jobs = Process.objects.filter(worker_type="storage-delete")
    assert jobs.filter(status="queued").count() == 2
    settings.ARCHIVE_STORAGE_UPLOAD = False
    drain_deletions(archive_storage())
    assert jobs.filter(status="exited", exit_code=0).count() == 2
    assert not any(path.exists() for path in [*roots, backup])
    for persona in (first, second):
        assert not (bucket / "personas" / persona.pk.hex).exists()
    assert (keep.path / "chrome_downloads/page.html").read_text() == snapshot.url
    assert len(list((bucket / "personas" / keep.pk.hex).rglob("part"))) == 1


@pytest.mark.django_db(transaction=True)
def test_persona_deletion_retries_busy_profile_and_late_upload(bucket, settings):
    from django.core.exceptions import ValidationError
    from django.db.models.functions import Now
    from archivebox.machine.models import Process
    from archivebox.personas.models import Persona
    from archivebox.storage.cleanup import drain_deletions
    from archivebox.storage.inputs import PersonaChanged, publish_persona

    settings.ARCHIVE_STORAGE_UPLOAD = True
    persona = Persona.objects.create(name="Personal")
    persona.ensure_dirs()
    root = persona.path
    jar = root / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File")
    publish_persona(persona)
    with persona.lock_runtime_for_crawl():
        Persona.objects.filter(pk=persona.pk).delete()
        assert jar.is_file()
        with pytest.raises(ValidationError, match="being deleted"):
            Persona.objects.create(name="PERSONAL")
        local = Process.objects.filter(worker_type="persona-delete-local", status="queued")
        assert local.get().started_at is not None
    # Keep the database timestamp shape used by the actual failed claim.
    assert local.update(retry_at=Now(), modified_at=Now()) == 1
    drain_deletions(archive_storage())
    assert not root.exists() and not local.exists()
    assert not list(bucket.rglob("cookies.txt"))

    # A worker loaded the old instance before deletion, then finished its
    # request after the first remote pass and same-name recreation.
    replacement = Persona.objects.create(name="Personal")
    replacement.ensure_dirs()
    jar.write_text("# Netscape HTTP Cookie File")
    with pytest.raises(PersonaChanged):
        publish_persona(persona, exports={"cookies.txt": b""})
    assert len(list(bucket.rglob("cookies.txt"))) == 1
    drain_deletions(archive_storage())
    assert not list(bucket.rglob("cookies.txt"))
    assert jar.read_text() == "# Netscape HTTP Cookie File"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("history", [True, False])
def test_continuous_storage_rescan_imports_timestamp_directory(bucket, history):
    import json
    from archivebox.core.models import Snapshot
    from archivebox.core.rescan import reconcile_rescan, rescan_paths, scan_page
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import MIGRATE_WORKER_TYPE

    Process.current()
    old = bucket / "1710000000"
    old.mkdir(parents=True)
    record = {
        "url": "https://archivebox.io/",
        "timestamp": old.name,
        "title": "ArchiveBox",
        "history": {"title": [{"status": "succeeded", "output": "ArchiveBox"}]},
    }
    if not history:
        record["history"] = {}
    (old / "index.json").write_text(json.dumps(record))
    (old / "title.txt").write_text(record["title"])
    state = {}
    assert 0 < scan_page(state, 20) <= 20
    job = Process.objects.get(pk=state["jobs"][MIGRATE_WORKER_TYPE], worker_type=MIGRATE_WORKER_TYPE)
    assert job.cmd[-1:] == [old.name]
    assert not Snapshot.objects.filter(timestamp=old.name).exists()
    paths = rescan_paths(job.cmd[3:])
    # A deletion arriving between LIST and ingest must win.
    marker = old / "DELETED_AT.txt"
    marker.write_text("2026-01-01T00:00:00+00:00")
    reconcile_rescan(paths)
    assert marker.exists() and not Snapshot.objects.filter(timestamp=old.name).exists()
    marker.unlink()
    reconcile_rescan(paths)
    snapshot = Snapshot.objects.get(timestamp=old.name)
    assert snapshot.url == record["url"] and snapshot.status == "sealed"
    assert not snapshot.fs_migration_needed and snapshot.retry_at is None
    if history:
        assert snapshot.archiveresult_set.get(plugin="title").output_str == record["title"]
    else:
        assert not snapshot.archiveresult_set.exists()
    current = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert (current / "title.txt").read_text() == record["title"]
    assert not (snapshot.output_dir / "title.txt").exists()
    assert not (old / "index.json").exists()
    manifest = json.loads((current / "index.jsonl").read_text().splitlines()[0])
    assert manifest["fs_version"] == snapshot.fs_version and manifest["status"] == "sealed"
    assert File.objects.filter(snapshot=snapshot, path=str((current / "title.txt").relative_to(bucket))).exists()


@pytest.mark.django_db(transaction=True)
def test_continuous_storage_rescan_honors_deletion(snapshot, bucket):
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.core.rescan import reconcile_rescan, scan_page
    from archivebox.machine.models import Process
    from archivebox.storage.cleanup import drain_deletions

    Process.current()
    assert snapshot.seal()
    assert snapshot.crawl.seal()
    snapshot.write_index_jsonl()
    root = snapshot.output_dir
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.mkdir(parents=True)
    index = remote / "index.jsonl"
    index.write_bytes((root / index.name).read_bytes())
    settled = timezone.now() - timedelta(hours=2)
    os.utime(index, (settled.timestamp(), settled.timestamp()))
    File.objects.filter(snapshot=snapshot).delete()
    pk = snapshot.pk
    rows = type(snapshot).objects.filter(pk=pk)
    rows.update(modified_at=settled)
    state = {}
    assert 0 < scan_page(state, 20) <= 20
    assert state["jobs"]["snapshot-rescan"]
    # Another writer begins deleting after the listing but before ingestion.
    marker = remote / "DELETED_AT.txt"
    for invalid in ("", (settled - timedelta(hours=1)).isoformat()):
        marker.write_text(invalid)
        reconcile_rescan([root])
        assert rows.get().status == "sealed"
    marker.write_text(timezone.now().isoformat())
    reconcile_rescan([root])
    assert rows.get().status == snapshot.DELETING_STATE
    state = {}
    scan_page(state, 20)
    assert "jobs" not in state
    saved = index.read_bytes()
    marker.unlink()
    File.objects.bulk_create([File(snapshot=snapshot, path=index.relative_to(bucket).as_posix(), size=index.stat().st_size)])
    snapshot.refresh_from_db()
    snapshot.delete()
    assert index.exists()
    scan_page(state, 20)
    assert "jobs" not in state
    reconcile_rescan([root])
    assert not rows.exists()
    drain_deletions(archive_storage())
    assert marker.is_file() and not index.exists()
    # An offline sync client restores an older copy after the job exits.
    index.write_bytes(saved)
    scan_page(state, 20)
    assert "jobs" not in state
    reconcile_rescan([root])
    assert not rows.exists()
    original = marker.read_bytes()
    drain_deletions(archive_storage())
    assert not index.exists() and marker.read_bytes() == original


@pytest.mark.django_db(transaction=True)
def test_delete_before_catalog_registration_blocks_remote_import(snapshot, bucket):
    from archivebox.core.rescan import scan_page
    from archivebox.machine.models import Machine
    from archivebox.storage.cleanup import drain_deletions

    Machine.current()
    assert snapshot.seal()
    snapshot.write_index_jsonl()
    root = snapshot.output_dir
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.mkdir(parents=True)
    index = remote / "index.jsonl"
    index.write_bytes((root / index.name).read_bytes())
    assert not File.objects.filter(snapshot=snapshot).exists()
    snapshot.delete()
    state = {}
    scan_page(state, 20)
    assert "jobs" not in state
    drain_deletions(archive_storage())
    # Only keys in the signed deletion job may be removed.
    assert index.is_file() and (remote / "DELETED_AT.txt").is_file()
    lines = (remote / "DELETED_AT.txt").read_text().splitlines()
    machine = Machine.current()
    assert lines[2] == f"machine: id={machine.pk.hex} hostname={machine.hostname}"
    assert lines[3] == 'method: api=python cmd="unknown"'
    original = (remote / "DELETED_AT.txt").read_bytes()
    scan_page(state, 20)
    assert "jobs" not in state
    drain_deletions(archive_storage())
    assert not index.exists() and (remote / "DELETED_AT.txt").read_bytes() == original


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("remote", [False, True])
def test_rescan_expires_only_deleted_snapshots(snapshot, request, remote):
    from datetime import timedelta
    from django.utils import timezone
    from archivebox.core.rescan import scan_page
    from archivebox.machine.models import Machine, Process
    from archivebox.storage.cleanup import drain_deletions

    Machine.current()
    root = snapshot.output_dir
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.jsonl").write_text(snapshot.url)
    if remote:
        root = request.getfixturevalue("bucket") / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    snapshot.delete()
    if remote:
        drain_deletions(archive_storage())
    marker = root / "DELETED_AT.txt"
    assert list(root.iterdir()) == [marker]
    state = {}
    for days in (89, 91):
        when = timezone.now() - timedelta(days=days)
        marker.write_text(when.isoformat())
        # A sync client can assign a fresh mtime to an expired marker.
        if days < 90:
            os.utime(marker, (when.timestamp(), when.timestamp()))
        # Even a plugin-only restore must be cleaned up before the marker
        # expires. Repeated discovery should leave a single durable request.
        original = marker.stat()
        leftover = root / ("index.jsonl" if days == 91 else "wget/images/late.png")
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_text(snapshot.url)
        jobs = Process.objects.filter(worker_type__in=["storage-delete", "storage-delete-local"], status="queued")
        for _ in range(2):
            assert scan_page(state, 20) <= 20
            assert leftover.is_file() and marker.is_file()
            assert jobs.count() == 1
            assert "jobs" not in state
        drain_deletions(archive_storage())
        assert not jobs.exists()
        assert list(root.iterdir()) == [marker]
        assert marker.read_text() == when.isoformat()
        assert marker.stat().st_mtime_ns == original.st_mtime_ns
        assert scan_page(state, 20) <= 20
        assert marker.read_text() == when.isoformat()
        if days > 90:
            # Replacement after discovery revokes the queued expiry. A
            # later pass can expire the original restored marker normally.
            assert jobs.count() == 1
            replacement = timezone.now().isoformat()
            marker.write_text(replacement)
            drain_deletions(archive_storage())
            assert marker.read_text() == replacement
            marker.write_text(when.isoformat())
            # Restore the original date as well. A newly written marker
            # without siblings is eligible for a read only after 90 days.
            os.utime(marker, (when.timestamp(), when.timestamp()))
            assert scan_page({}, 20) <= 20
            assert jobs.count() == 1
        drain_deletions(archive_storage())
        assert marker.exists() == (days < 90)
        assert "jobs" not in state
        if days < 90:
            # Only the normal directory walk. No repeated marker reads,
            # sibling probes or extra page reservations on the idle pass.
            assert scan_page(state, 20) == (5 if remote else 11)
    if not remote:
        assert not root.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("remote", [False, True])
def test_queued_cleanup_concurrent_removal(snapshot, request, remote):
    import shutil
    import sys
    from archivebox.core.rescan import scan_page
    from archivebox.machine.models import Machine, Process
    from archivebox.storage.cleanup import drain_deletions

    Machine.current()
    root = snapshot.output_dir
    root.mkdir(parents=True, exist_ok=True)
    if remote:
        root = request.getfixturevalue("bucket") / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    snapshot.delete()
    drain_deletions(archive_storage())
    marker = root / "DELETED_AT.txt"
    original = marker.read_bytes()
    folder = root / "wget"
    folder.mkdir()
    (root / "index.jsonl").write_text(snapshot.url)
    assert scan_page({}, 20) <= 20
    job = Process.objects.get(worker_type="storage-delete" if remote else "storage-delete-local", status="queued")

    # Remove the real directory just before rmtree's final syscall, so
    # the race is reproducible without replacing any filesystem operations.
    removed = False

    def remove_first(frame, event, arg):
        nonlocal removed
        if event == "c_call" and arg is os.rmdir and frame.f_globals is vars(shutil) and not removed:
            folder.rmdir()
            removed = True

    previous = sys.getprofile()
    try:
        sys.setprofile(remove_first)
        drain_deletions(archive_storage())
    finally:
        sys.setprofile(previous)
    job.refresh_from_db()
    assert removed
    assert job.exit_code == 0
    assert list(root.iterdir()) == [marker]
    assert marker.read_bytes() == original


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("replace", [False, True])
def test_queued_cleanup_requires_original_marker(snapshot, replace):
    from django.utils import timezone
    from archivebox.core.rescan import scan_page
    from archivebox.machine.models import Machine, Process
    from archivebox.storage.cleanup import drain_deletions

    Machine.current()
    root = snapshot.output_dir
    root.mkdir(parents=True, exist_ok=True)
    snapshot.delete()
    marker = root / "DELETED_AT.txt"
    (root / "title").mkdir()
    assert scan_page({}, 20) <= 20
    job = Process.objects.get(worker_type="storage-delete-local", status="queued")
    marker.unlink()
    updated = timezone.now().isoformat()
    if replace:
        marker.write_text(updated)
    drain_deletions(archive_storage())
    job.refresh_from_db()
    assert job.exit_code == 0
    assert (root / "title").is_dir()
    assert marker.exists() == replace
    if replace:
        assert marker.read_text() == updated


@pytest.mark.django_db(transaction=True)
def test_marker_listing_across_pages(snapshot):
    from datetime import UTC, datetime
    import json
    from archivebox.core.rescan import _snapshot_objects

    root = snapshot.output_dir
    root.mkdir(parents=True, exist_ok=True)
    snapshot.delete()
    marker = root / "DELETED_AT.txt"
    (root / "title").mkdir()
    title = root / "title/title.txt"
    title.write_text(snapshot.url)
    index = root / "index.jsonl"
    index.write_text(snapshot.url)

    def entry(path):
        info = path.stat()
        return path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix(), datetime.fromtimestamp(info.st_mtime, UTC), info.st_size

    parent = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    for first, second in ((marker, title), (title, marker), (marker, index)):
        # The scanner may restart between the two provider pages.
        _, edge = _snapshot_objects([entry(first)], None)
        groups, edge = _snapshot_objects([entry(second)], json.loads(json.dumps(edge)))
        assert groups[parent][0] == entry(marker)[1].timestamp()
        assert groups[parent][1] is True
        groups, _ = _snapshot_objects([entry(index)], edge)
        assert parent not in groups


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation", ["save", "update", "bulk_update", "crawl"])
def test_owner_changes_move_saved_files_after_commit(snapshot, bucket, django_user_model, operation):
    import json
    from django.db import transaction
    from archivebox.cli.archivebox_crawl import transfer_owner_cmd
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import TRANSFER_WORKER_TYPE

    Process.current()
    snapshot.crawl.status = "sealed"
    snapshot.crawl.retry_at = None
    snapshot.crawl.save(update_fields=["status", "retry_at"])
    snapshot.status = "sealed"
    snapshot.retry_at = None
    snapshot.fs_version = Snapshot.filesystem.current
    snapshot.save(update_fields=["status", "retry_at", "fs_version"])
    original = snapshot.output_dir
    before = bucket / original.relative_to(CONSTANTS.ARCHIVE_DIR)
    before.mkdir(parents=True)
    snapshot.write_index_jsonl(output_dir=before)
    (before / "title.txt").write_text(snapshot.url)
    owner = django_user_model.objects.create_user(username="queue-new-owner")
    target = bucket / "users" / owner.username / original.relative_to(CONSTANTS.USERS_DIR / snapshot.created_by.username)
    with transaction.atomic():
        if operation == "crawl":
            snapshot.crawl.created_by = owner
            snapshot.crawl.save(update_fields=["created_by"])
        elif operation == "update":
            Snapshot.objects.filter(pk=snapshot.pk).update(owner=owner)
        elif operation == "bulk_update":
            snapshot.owner = owner
            Snapshot.objects.bulk_update([snapshot], ["owner"])
        else:
            snapshot.owner = owner
            snapshot.save(update_fields=["owner"])
        job = Process.objects.get(worker_type=TRANSFER_WORKER_TYPE, status="queued")
        assert not target.exists()
        assert (before / "title.txt").read_text() == snapshot.url
    transfer_owner_cmd.main(args=[*job.cmd[2:], "--process-id", str(job.pk)], standalone_mode=False)
    snapshot.refresh_from_db()
    assert snapshot.created_by == owner
    assert (target / "title.txt").read_text() == snapshot.url
    assert not (before / "title.txt").exists()
    records = [json.loads(line) for line in (target / "index.jsonl").read_text().splitlines()]
    assert records[0]["created_by_username"] == owner.username
    assert records[0]["crawl_id"] == str(snapshot.crawl_id)
    assert next(r for r in records if r["type"] == "Crawl")["created_by"] == owner.username


@pytest.mark.django_db(transaction=True)
def test_repeated_owner_transfer_keeps_remote_history(snapshot, bucket, django_user_model):
    from archivebox.cli.archivebox_crawl import transfer_owner_cmd
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import enqueue_crawl_owner_transfer

    Process.current()
    crawl = snapshot.crawl
    crawl.status, crawl.retry_at = "sealed", None
    crawl.save(update_fields=["status", "retry_at"])
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    original = snapshot.output_dir
    remote = bucket / original.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.mkdir(parents=True)
    (remote / "index.jsonl").write_bytes((original / "index.jsonl").read_bytes())
    for number, owner in enumerate((django_user_model.objects.create_user(username="archivebox"), crawl.created_by), 1):
        job = enqueue_crawl_owner_transfer(crawl, owner.pk)
        transfer_owner_cmd.main(args=[*job.cmd[2:], "--process-id", str(job.pk)], standalone_mode=False)
        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.created_by_id == owner.pk
        local = snapshot.output_dir
        remote = bucket / local.relative_to(CONSTANTS.ARCHIVE_DIR)
        history = (local / "moves.jsonl").read_bytes()
        assert len(history.splitlines()) == number
        assert (remote / "moves.jsonl").read_bytes() == history
        assert (remote / "index.jsonl").read_bytes() == (local / "index.jsonl").read_bytes()


@pytest.mark.django_db(transaction=True)
def test_update_repairs_remote_manifest_without_restoring_files(snapshot, bucket):
    from archivebox.cli.archivebox_update import process_all_db_snapshots

    assert snapshot.seal()
    root = snapshot.output_dir
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.mkdir(parents=True)
    snapshot.write_index_jsonl(output_dir=remote)
    payload = remote / Path(__file__).name
    payload.write_bytes(Path(__file__).read_bytes())
    before = (remote / "index.jsonl").read_bytes()
    File.objects.filter(snapshot=snapshot).delete()
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    assert process_all_db_snapshots(snapshots=selected, reconcile=True)["deferred"] == 1
    assert not File.objects.filter(snapshot=snapshot).exists()
    snapshot.crawl.status = "sealed"
    snapshot.crawl.retry_at = None
    snapshot.crawl.save(update_fields=["status", "retry_at"])
    for _ in range(2):
        stats = process_all_db_snapshots(snapshots=selected, reconcile=True)
        assert stats["errors"] == stats["deferred"] == 0
        assert File.objects.filter(snapshot=snapshot, path=payload.relative_to(bucket).as_posix()).count() == 1
        assert not (root / payload.name).exists()
        assert (remote / "index.jsonl").read_bytes() == before
