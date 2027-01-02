"""Archive names are relative to the existing archive mount on every backend."""

from archivebox.storage.backends import ArchiveStorage
import hashlib
import json
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import storages

from archivebox.config.constants import CONSTANTS
from archivebox.core.models import ArchiveResult
from archivebox.storage.models import File

pytestmark = pytest.mark.django_db


def test_reconcile_preserves_inferred_mime_without_rewriting_the_report(snapshot):
    from archivebox.storage.inventory import reconcile_result_files

    files = {"summary.txt": {"size": 8}, "empty.html": {"size": 0, "mimetype": ""}}
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", output_files=files)
    reconcile_result_files([result], observed={}, extras={result.pk: files})
    result.refresh_from_db()
    assert result.output_files == files
    assert result.output_size == 8
    assert result.output_mimetypes == "text/plain"


def test_truncated_wget_name_matches_catalog_at_seal(snapshot):
    import os

    from archivebox.storage.inventory import reconcile_result_files, snapshot_files

    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", status="succeeded")
    # A Linux producer can pass native paths that APFS cannot create. Exercise
    # the completed scan at the boundary where it becomes persistent JSON.
    native = os.fsdecode(b"siteforce%3A\xe4.html")
    escaped = "siteforce%253A%E4.html"
    info = {"extension": "html", "mimetype": "text/html", "size": 5}
    reconcile_result_files([result], observed={}, complete=True, extras={result.pk: {native: info}})
    result.refresh_from_db()
    assert result.output_files == {escaped: info}
    assert result.output_size == 5
    snapshot.write_index_jsonl()
    files = snapshot_files(
        snapshot,
        [(result.pk, result.plugin, result.output_files)],
        file_sizes={snapshot.output_dir / "wget" / native: 5},
    )
    row = next(record for record in files if record["path"].endswith(f"/wget/{escaped}"))
    assert row["archiveresult_id"] == result.pk


@pytest.mark.parametrize("stage", ["seal", "backfill"])
def test_shared_output_metadata_matches_final_bytes(snapshot, stage):
    from archivebox.storage.maintenance import update_storage

    root = snapshot.output_dir
    loads = root / "chrome/frame_loads.json"
    loads.parent.mkdir(parents=True, exist_ok=True)
    loads.write_text("[]")
    early = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__01_chrome_tab.daemon.bg",
        status="succeeded",
        output_files={loads.name: {"size": loads.stat().st_size, "mimetype": "application/json"}},
        output_size=loads.stat().st_size,
    )
    loads.write_text(json.dumps([{"url": snapshot.url}]))
    size = loads.stat().st_size
    late = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="chrome",
        hook_name="on_Snapshot__30_chrome_navigate",
        status="succeeded",
        output_files={"chrome/frame_loads.json": {"size": size, "mimetype": "application/json"}},
        output_size=size,
    )
    font = root / "responses/latin-normal.woff2"
    font.parent.mkdir(exist_ok=True)
    font.write_bytes((Path(__file__).parents[1] / "templates/static/fonts/open-sans" / font.name).read_bytes())
    face = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status="succeeded",
        output_files={font.name: {"size": font.stat().st_size, "mimetype": "", "extension": "woff2"}},
        output_size=font.stat().st_size,
    )
    proof = root / "opentimestamps/hashes.json.ots"
    proof.parent.mkdir(exist_ok=True)
    proof.write_bytes((Path(__file__).parent / "fixtures/legacy_proofs/opentimestamps/stamp-tc1mgx85" / proof.name).read_bytes())
    stamp = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="opentimestamps",
        status="succeeded",
        output_files={proof.name: {"size": proof.stat().st_size, "mimetype": ""}},
        output_size=proof.stat().st_size,
    )
    selected = None
    if stage == "seal":
        snapshot.finalize_output_metadata()
    else:
        snapshot.status = "sealed"
        snapshot.retry_at = None
        snapshot.save()
        snapshot.write_index_jsonl()
        selected = type(snapshot).objects.filter(pk=snapshot.pk)
        update_storage(selected, "backfill", batch_size=1)

    for result, path, mime in (
        (early, loads, "application/json"),
        (late, loads, "application/json"),
        (face, font, "font/woff2"),
        (stamp, proof, "application/vnd.opentimestamps.ots"),
    ):
        result.refresh_from_db()
        (metadata,) = result.output_files.values()
        assert metadata["size"] == result.output_size == path.stat().st_size
        assert metadata["mimetype"] == mime
        if stage == "backfill":
            row = File.objects.get(snapshot=snapshot, path=path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix())
            assert (row.size, row.mimetype) == (result.output_size, mime)
    snapshot.refresh_from_db()
    assert snapshot.output_size == sum(p.stat().st_size for p in (loads, proof, font))
    if stage == "backfill":
        # Revisit an older catalog that used the system's spreadsheet MIME
        # type and recorded the listener's early size. Keep stable file IDs.
        files = File.objects.filter(snapshot=snapshot)
        ids = set(files.values_list("pk", flat=True))
        files.filter(path__endswith="/hashes.json.ots").update(mimetype="application/vnd.oasis.opendocument.spreadsheet-template")
        files.filter(path__endswith="/frame_loads.json").update(size=2)
        assert selected is not None
        update_storage(selected, "backfill", batch_size=1)
        assert set(files.values_list("pk", flat=True)) == ids
        assert files.get(path__endswith="/hashes.json.ots").mimetype == "application/vnd.opentimestamps.ots"
        assert files.get(path__endswith="/frame_loads.json").size == size


def test_local_recapture_replaces_producer_and_drops_vanished_files(snapshot):
    from archivebox.machine.models import Machine, Process
    from archivebox.storage.inventory import register_local_snapshot

    title = snapshot.output_dir / "title/title.txt"
    title.parent.mkdir(parents=True)
    old = title.with_name("old.txt")
    old.write_text("old")
    rows = File.objects.filter(snapshot=snapshot)
    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded")
    for text in ("first", "later"):
        hook = Process.objects.create(machine=Machine.current(), process_type="hook", status="exited")
        title.write_text(text)
        result.process = hook
        result.output_files = {"title.txt": {"size": len(text)}}
        result.save()
        inventory = snapshot.finalize_output_metadata()
        snapshot.write_index_jsonl()
        register_local_snapshot(snapshot, inventory=inventory)
        entry = rows.get(path__endswith="/title/title.txt")
        assert entry.process_id == hook.pk
        assert entry.archiveresult_id == result.pk
        if text == "first":
            assert rows.filter(path__endswith="/title/old.txt").exists()
            old.unlink()
    assert not rows.filter(path__endswith="/title/old.txt").exists()
    assert rows.get(path__endswith="/index.jsonl").size == (snapshot.output_dir / "index.jsonl").stat().st_size


def test_file_field_uses_existing_archive(snapshot):
    path = snapshot.output_dir / "wget" / "space & café%20.html"
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    entry = File(snapshot=snapshot)
    entry.path.save(name, ContentFile(b"one"))
    entry.refresh_from_db()
    assert entry.id.version == 7
    assert entry.path.name == name
    assert entry.path.storage is storages["archive"]
    assert Path(entry.path.path) == path
    assert path.read_bytes() == b"one"
    path.write_bytes(b"two")
    with entry.path.open("rb") as stream:
        assert stream.read() == b"two"


def test_upload_reads_one_snapshot_catalog_without_server_cursors(snapshot):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.storage.inventory import register_snapshots

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        status="succeeded",
        output_files={"title.txt": {"size": 20}},
    )
    (snapshot.output_dir / "title").mkdir(parents=True)
    (snapshot.output_dir / "title/title.txt").write_bytes(b"a" * 20)
    snapshot.write_index_jsonl()
    assert register_snapshots([snapshot], ArchiveResult, File, "default") == set()
    with CaptureQueriesContext(connection) as queries:
        assert register_snapshots([snapshot], ArchiveResult, File, "default") == {snapshot.pk}
    # Both sets are consumed in full. PostgreSQL DECLARE/FETCH/CLOSE
    # adds round trips to the remote database for each one.
    assert all("DECLARE " not in query["sql"].upper() for query in queries)
    entry = File.objects.get(snapshot=snapshot, archiveresult=result)
    assert entry.path.name == (snapshot.output_dir / "title/title.txt").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    assert entry.size == 20

    # A result arriving after publication must still join the same catalog.
    late = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        status="succeeded",
        output_files={"page.html": {"size": 37}},
    )
    (snapshot.output_dir / "wget").mkdir()
    (snapshot.output_dir / "wget/page.html").write_bytes(b"b" * 37)
    assert register_snapshots([snapshot], ArchiveResult, File, "default") == {snapshot.pk}
    assert File.objects.get(snapshot=snapshot, archiveresult=late).size == 37
    assert File.objects.get(snapshot=snapshot, archiveresult=result).pk == entry.pk


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["backfill", "upload"])
@pytest.mark.parametrize("version", ["0.9.4", "0.9.5"])
def test_missing_manifest_never_publishes_partial_capture(snapshot, settings, tmp_path, action, version):
    import click

    from archivebox.storage.maintenance import update_storage

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    # A failed or imported capture can have bytes without a download date,
    # ArchiveResult or a local index. The directory alone proves nothing.
    snapshot.fs_version = version
    snapshot.save(update_fields=["fs_version"])
    assert snapshot.seal()
    root = snapshot.output_dir
    root.mkdir(parents=True)
    (root / "notes.txt").write_text(snapshot.url)
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    for placeholder in (False, True):
        if placeholder:
            (root / "index.jsonl").touch()
        with pytest.raises(click.ClickException):
            update_storage(selected, action, batch_size=1)
        assert not File.objects.filter(snapshot=snapshot).exists()
        assert not bucket.exists()
        snapshot.refresh_from_db()
        assert snapshot.fs_version == version
    snapshot.write_index_jsonl()
    update_storage(selected, action, batch_size=1)
    assert {Path(name).name for name in File.objects.filter(snapshot=snapshot).values_list("path", flat=True)} == {
        "index.jsonl",
        "notes.txt",
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("version", ["0.9.0", "0.9.4", "0.9.5"])
def test_backfill_requires_the_snapshot_manifest_before_registering_plugin_outputs(snapshot, tmp_path, version):
    import click
    from django.utils import timezone
    from archivebox.storage.maintenance import update_storage

    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status="succeeded",
        output_files={"index.jsonl": {"size": 3}},
    )
    snapshot.fs_version = version
    snapshot.downloaded_at = timezone.now()
    snapshot.save(update_fields=["downloaded_at", "fs_version"])
    assert snapshot.seal()
    snapshot.write_index_jsonl()
    root = snapshot.output_dir
    (root / "responses").mkdir()
    (root / "responses/index.jsonl").write_bytes(b"{}\n")
    other = tmp_path / "other-node"
    root.rename(other)
    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    sibling = type(snapshot).objects.create(crawl=snapshot.crawl, url="https://www.postgresql.org/docs/current/")
    assert sibling.seal()
    sibling.write_index_jsonl()
    with pytest.raises(click.ClickException, match="index.jsonl"):
        update_storage(type(snapshot).objects.filter(pk__in=[snapshot.pk, sibling.pk]), "backfill", batch_size=2)
    assert not File.objects.filter(snapshot=snapshot).exists()
    assert Path(File.objects.get(snapshot=sibling).path.path) == sibling.output_dir / "index.jsonl"

    other.rename(root)
    update_storage(selected, "backfill", batch_size=1)
    root.rename(other)
    # A peer can use the registered root without having a local copy.
    update_storage(selected, "backfill", batch_size=1)
    rows = File.objects.filter(snapshot=snapshot)
    assert rows.count() == 2
    manifest = rows.get(archiveresult=None)
    assert Path(manifest.path.path) == root / "index.jsonl"
    assert manifest.size == (other / "index.jsonl").stat().st_size
    assert Path(rows.get(archiveresult=result).path.path) == root / "responses/index.jsonl"


@pytest.mark.django_db(transaction=True)
def test_backfill_keeps_live_files_when_snapshot_and_result_deleted_after_scan(snapshot):
    from archivebox.storage.inventory import register_files, snapshot_files

    removed = type(snapshot).objects.create(crawl=snapshot.crawl, url="https://www.postgresql.org/docs/current/")
    results = [
        ArchiveResult.objects.create(snapshot=snapshot, plugin=plugin, status="succeeded", output_files={name: {"size": 20}})
        for plugin, name in (("title", "title.txt"), ("wget", "page.html"))
    ]
    removed.write_index_jsonl()
    snapshot.write_index_jsonl()
    for result in results:
        (snapshot.output_dir / result.plugin).mkdir()
        (snapshot.output_dir / result.plugin / next(iter(result.output_files))).write_bytes(b"x" * 20)
    batch = list(snapshot_files(removed, []))
    batch.extend(snapshot_files(snapshot, [(result.pk, result.plugin, result.output_files) for result in results]))
    assert {item["snapshot_id"] for item in batch} == {removed.pk, snapshot.pk}
    assert {item["archiveresult_id"] for item in batch} == {None, results[0].pk, results[1].pk}
    expected = {
        (item["path"], item["archiveresult_id"])
        for item in batch
        if item["snapshot_id"] == snapshot.pk and item["archiveresult_id"] != results[0].pk
    }
    removed.delete()
    results[0].delete()
    register_files(batch, File, "default")
    assert set(File.objects.values_list("path", "archiveresult_id")) == expected


@pytest.mark.parametrize("version", ["0.7.0", "0.9.5"])
@pytest.mark.django_db(transaction=True)
def test_backfill_preserves_files_and_is_restartable(snapshot, version):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    from archivebox.misc.db import migration_lock

    snapshot.fs_version = version
    snapshot.save(update_fields=["fs_version"])
    root = snapshot.output_dir
    (root / "hashes").mkdir(parents=True, exist_ok=True)
    (root / "wget").mkdir(exist_ok=True)
    (root / "wget/unlisted").write_bytes(b"no tree walk")
    for name, size in [("wget/page.html", 13), ("wget/body.css", 15), ("title.txt", 22), ("assets/image.png", 4), ("title/legacy.txt", 10)]:
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b"a" * size)
    (root / "index.json").write_bytes(b"{}")
    (root / "alias").symlink_to(root / "index.json")
    (root / "hashes/hashes.json").write_text(
        json.dumps(
            {
                "files": [
                    {"path": "wget/page.html", "size": 13},
                    {"path": "assets/", "is_dir": True},
                    {"path": "assets/image.png", "size": 4},
                    {"path": "../escape", "size": 7},
                ],
            },
        ),
    )
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        status="succeeded",
        output_files={
            "page.html": {"mimetype": "text/html"},
            "wget/body.css": {"size": 15},
            "title.txt": {"root_relative": True, "size": 22},
            "../escape": {},
            "/other": {},
            ".persona/cookies": {},
        },
    )
    ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_files=["legacy.txt"])

    from archivebox.storage.maintenance import update_storage

    selected = type(snapshot).objects.filter(pk=snapshot.pk)
    selected.update(status="sealed", retry_at=None)

    def backfill():
        before = set(File.objects.values_list("id", flat=True))
        # The write guard rejects intermediate schemas unless this connection
        # owns the migration lock. Release it before scanning any files.
        with migration_lock():
            MigrationExecutor(connection).migrate([("storage", "0001_initial")])
            MigrationExecutor(connection).migrate([("storage", "0002_register_snapshot_files")])
            assert set(File.objects.values_list("id", flat=True)) == before
            # Run backfill against the installed schema after proving the old
            # registration migration did not walk or replace the local archive.
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes("storage"))
            assert set(File.objects.values_list("id", flat=True)) == before
        update_storage(selected, "backfill", batch_size=1)
        snapshot.refresh_from_db()
        assert not snapshot.fs_migration_needed and snapshot.output_dir.name == snapshot.pk.hex
        return {Path(row.path.path).relative_to(snapshot.output_dir).as_posix(): row for row in File.objects.filter(snapshot=snapshot)}

    files = backfill()
    if root != snapshot.output_dir:
        assert not root.exists()
    root = snapshot.output_dir
    assert files.keys() == {
        "index.jsonl",
        "index.json",
        "hashes/hashes.json",
        "wget/unlisted",
        "wget/page.html",
        "wget/body.css",
        "title.txt",
        "assets/image.png",
        "title/legacy.txt",
    }
    assert files["wget/page.html"].archiveresult_id == result.id
    assert files["wget/page.html"].size == 13
    assert files["wget/body.css"].size == 15
    assert files["assets/image.png"].mimetype == "image/png"
    assert files["assets/image.png"].archiveresult_id is None
    assert files["index.json"].size == 2
    assert files == backfill()
    assert (root / "alias").is_symlink()
    assert (root / "wget/unlisted").read_bytes() == b"no tree walk"
    assert (root / "assets/image.png").read_bytes() == b"a" * 4


def test_upload_catalog_escapes_incomplete_utf8_in_inventory(snapshot, settings, tmp_path):
    import os

    from archivebox.storage.workers import upload

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": tmp_path / "bucket"},
        },
    }
    root = snapshot.output_dir
    (root / "hashes").mkdir(parents=True, exist_ok=True)
    # POSIX names can contain incomplete UTF-8. An inventory can travel to
    # a node whose filesystem refuses to create those names (e.g. APFS).
    raw = b"wget/" + b"x" * 233 + b"\xf2\x9f\x80.html"
    escaped = "wget/" + "x" * 233 + "%F2%9F%80.html"
    (root / "hashes/hashes.json").write_text(
        json.dumps({"files": [{"path": os.fsdecode(raw), "size": 5}]}),
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    name = (root / escaped).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    from archivebox.storage.inventory import storage_name

    assert storage_name(os.fsdecode(raw)) == escaped
    assert not File.objects.filter(snapshot=snapshot, path=name).exists()
    (root / "wget").mkdir()
    (root / escaped).write_bytes(b"hello")
    upload("snapshot", snapshot.pk)
    assert File.objects.get(snapshot=snapshot, path=name).size == 5


def test_upload_is_explicit_and_local_reads_take_precedence(snapshot, settings, tmp_path):
    from archivebox.storage.workers import upload

    # Exercise the Django storage API against two independent real filesystems.
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": tmp_path / "bucket"},
        },
    }
    storage = storages["archive"]
    path = snapshot.output_dir / "title" / "title.txt"
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    assert storage.save(name, ContentFile(b"title")) == name
    remote = tmp_path / "bucket" / name
    with pytest.raises(type(snapshot).DoesNotExist):
        upload("snapshot", snapshot.pk)
    assert not remote.exists()
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_files={"title.txt": {"size": 5}})
    (path.parent / "alias").symlink_to(path)
    upload("snapshot", snapshot.pk)
    upload("snapshot", snapshot.pk)
    assert remote.read_bytes() == path.read_bytes() == b"title"
    assert not (remote.parent / "alias").exists()
    entry = File.objects.get(snapshot=snapshot, path=name)
    path.write_bytes(b"other")
    with entry.path.open("rb") as stream:
        assert stream.read() == b"other"
    # Equal sizes cannot establish that the stored copy is current.
    upload("snapshot", snapshot.pk)
    assert remote.read_bytes() == path.read_bytes() == b"other"
    assert list(remote.parent.glob("title*.txt")) == [remote]
    path.unlink()
    assert storage.exists(name) and storage.size(name) == 5
    assert "title.txt" in storage.listdir(str(Path(name).parent))[1]
    with File.objects.get(pk=entry.pk).path.open("rb") as stream:
        assert stream.read() == b"other"
    assert not path.exists()
    remote.unlink()
    path.write_bytes(b"updated title")
    entry.mimetype = ""
    entry.save(update_fields=["mimetype"])
    upload("snapshot", snapshot.pk)
    entry.refresh_from_db()
    assert entry.size == len(remote.read_bytes()) == len(b"updated title")
    assert entry.mimetype == "text/plain"


@pytest.mark.parametrize("conflict", [False, True])
def test_upload_continues_past_slow_object_in_first_batch(snapshot, settings, tmp_path, conflict):
    import os
    import time
    from concurrent.futures import ThreadPoolExecutor

    from archivebox.storage.workers import checkpoint_path, read_checkpoint, upload

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    root = snapshot.output_dir
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    image = (Path(__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
    (root / "screenshot").mkdir(parents=True, exist_ok=True)
    (root / "screenshot/screenshot.png").write_bytes(image)
    (root / "responses").mkdir()
    for i in range(130):
        (root / "responses" / str(i)).write_bytes(image)
    snapshot.write_index_jsonl()
    assert snapshot.seal()

    # Hold a real remote comparison open while the remaining workers publish
    # more than two batches. A batch barrier leaves those workers idle.
    first = remote / "screenshot/screenshot.png"
    first.parent.mkdir(parents=True)
    os.mkfifo(first)
    siblings = [remote / "responses" / str(i) for i in range(130)]

    def finish_comparison():
        import errno

        deadline = time.monotonic() + 10
        while True:
            try:
                fd = os.open(first, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno != errno.ENXIO or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        os.set_blocking(fd, True)
        with os.fdopen(fd, "wb") as stream:
            while time.monotonic() < deadline:
                if all(path.exists() and path.stat().st_size == len(image) for path in siblings):
                    break
                time.sleep(0.01)
            complete = all(path.exists() and path.stat().st_size == len(image) for path in siblings)
            stream.write(b"previous" if conflict else image)
            return complete

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            finished = pool.submit(finish_comparison)
            if conflict:
                with pytest.raises(FileExistsError):
                    upload("snapshot", snapshot.pk)
            else:
                upload("snapshot", snapshot.pk)
            assert finished.result(), "The slow comparison blocked later batches"
    finally:
        first.unlink()

    assert all(path.read_bytes() == image for path in siblings)
    saved = read_checkpoint(checkpoint_path(storages["archive"], snapshot))
    if conflict:
        assert first.relative_to(remote).as_posix() not in saved
    else:
        siblings.append(first)
    for path in siblings:
        assert saved[path.relative_to(remote).as_posix()][-1] == hashlib.sha256(image).hexdigest()


def test_large_upload_checkpoint_writes_scale_with_outputs(snapshot, settings, tmp_path):
    import sys

    from archivebox.storage.workers import checkpoint_path, read_checkpoint, save_checkpoint, upload

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    root = snapshot.output_dir
    assets = root / "responses"
    assets.mkdir(parents=True)
    body = (Path(__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
    for i in range(1025):
        (assets / f"{i}.png").write_bytes(body)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    checkpoint = checkpoint_path(storages["archive"], snapshot)
    sizes = []
    first = None

    def observe(frame, event, arg):
        nonlocal first
        if event == "return" and frame.f_code is save_checkpoint.__code__ and frame.f_locals["path"] == checkpoint:
            sizes.append(checkpoint.stat().st_size)
            if first is None:
                first = checkpoint.read_bytes()

    previous = sys.getprofile()
    sys.setprofile(observe)
    try:
        upload("snapshot", snapshot.pk)
    finally:
        sys.setprofile(previous)

    # Count actual bytes replaced on disk. Each intermediate file should
    # cover at least twice the progress of the previous one, plus a final flush.
    assert 0 < sizes[0] < sizes[-1]
    assert sum(sizes) <= 3 * sizes[-1]
    saved = read_checkpoint(checkpoint)
    remote = bucket / assets.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert len(list(remote.iterdir())) == 1025
    digest = hashlib.sha256(body).hexdigest()
    for path in remote.iterdir():
        assert saved[f"responses/{path.name}"][-1] == digest == hashlib.sha256(path.read_bytes()).hexdigest()

    # A killed worker can leave more objects in the bucket than in the
    # checkpoint. Resume by replacing the different object at its exact key.
    assert first is not None
    checkpoint.write_bytes(first)
    pending = next(name for name in saved if name.startswith("responses/") and name not in json.loads(first))
    conflict = remote / Path(pending).name
    conflict.write_bytes(b"changed")
    upload("snapshot", snapshot.pk)
    assert conflict.read_bytes() == body
    assert read_checkpoint(checkpoint) == saved


def test_storage_rejects_invalid_names_and_external_symlinks(tmp_path):
    from django.core.exceptions import SuspiciousFileOperation

    storage = storages["archive"]
    outside = tmp_path / "outside"
    outside.mkdir()
    CONSTANTS.ARCHIVE_DIR.mkdir(exist_ok=True)
    (CONSTANTS.ARCHIVE_DIR / "escape").symlink_to(outside)
    for name in ("../escape", "escape/file", ".persona/cookies", "wget//page", "wget\\page"):
        with pytest.raises(SuspiciousFileOperation):
            storage.save(name, ContentFile(b"private"))
    assert not list(outside.iterdir())


def test_worker_uses_seals_and_recovers_late_subprocess_writes(snapshot, settings, tmp_path):
    from django.utils import timezone

    from archivebox.storage.backends import archive_storage
    from archivebox.storage.workers import reconcile

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": tmp_path / "bucket"},
        },
    }
    storage = archive_storage()
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"first")
    dest = tmp_path / "bucket" / path.relative_to(CONSTANTS.ARCHIVE_DIR)
    verified = {}
    reconcile(storage, verified)
    assert not dest.exists()
    before = timezone.now()
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, verified, since=before)
    assert dest.read_bytes() == b"first"
    # No Django model changes after publication. A periodic pass still finds
    # late receipts and checks the same output paths after a worker restart.
    (path.parent / "receipt.txt").write_bytes(b"late")
    reconcile(storage, verified, since=timezone.now())
    assert not (dest.parent / "receipt.txt").exists()
    reconcile(storage, verified)
    assert (dest.parent / "receipt.txt").read_bytes() == b"late"
    assert File.objects.get(snapshot=snapshot, path__endswith="/receipt.txt").size == 4
    reconcile(storage, {})
    assert dest.read_bytes() == path.read_bytes()

    key = (storage.remote, type(snapshot), snapshot.pk)
    assert key in verified
    # All nodes see this row, even after its local directory has moved away.
    # The remaining remote copy must survive, and returning files need a
    # complete first walk without a stale cutoff from this machine.
    root = snapshot.output_dir
    moved = root.rename(tmp_path / "moved")
    (moved / "title" / "another.txt").write_bytes(b"another")
    since = reconcile(storage, verified)
    assert key not in verified
    assert dest.read_bytes() == b"first"
    moved.rename(root)
    snapshot.save(update_fields=["modified_at"])
    reconcile(storage, verified, since=since)
    assert (dest.parent / "another.txt").read_bytes() == b"another"
    assert key in verified
    snapshot.status = snapshot.StatusChoices.QUEUED
    snapshot.save(update_fields=["status"])
    reconcile(storage, verified)
    assert key not in verified


@pytest.mark.django_db(transaction=True)
def test_remote_restore_releases_database_and_filesystem_locks(snapshot, settings, tmp_path):
    import fcntl

    from django.db import connection
    from archivebox.crawls.locks import crawl_lifecycle_lock, crawl_lifecycle_lock_path
    from archivebox.storage.backends import restore_snapshot
    from archivebox.storage.workers import reconcile

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    output = snapshot.output_dir / "notes.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storages["archive"], {})
    output.unlink()
    key = str(snapshot.crawl_id)
    with crawl_lifecycle_lock(key) as claimed:
        assert claimed and not connection.in_atomic_block
        with crawl_lifecycle_lock(key, blocking=False) as nested:
            assert nested
            # A second descriptor must be able to acquire the file lock
            # while the runner still owns its renewable database claim.
            lock = crawl_lifecycle_lock_path(key)
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open("a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                restore_snapshot(snapshot)
        from archivebox.crawls.models import Crawl
        from archivebox.misc.db import uses_crawl_claims

        if not uses_crawl_claims():
            other = Crawl.objects.create(urls="https://www.djangoproject.com/")
            with crawl_lifecycle_lock(str(other.pk), blocking=False) as independent:
                assert independent
    assert output.read_text() == snapshot.url


@pytest.mark.parametrize("directory_exists", [True, False], ids=["existing-directory", "missing-directory"])
def test_restore_creates_only_missing_directories(snapshot, settings, tmp_path, monkeypatch, directory_exists):
    from django.core.files.base import ContentFile

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    output = snapshot.output_dir / "readability" / "content.txt"
    output.parent.parent.mkdir(parents=True, exist_ok=True)
    if directory_exists:
        output.parent.mkdir(parents=True, exist_ok=True)
    name = output.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    payload = b"archived content"
    assert storages["archive_remote"].save(name, ContentFile(payload)) == name

    mkdir = Path.mkdir
    output_mkdirs = []

    def count_output_mkdir(path, *args, **kwargs):
        if path == output.parent:
            output_mkdirs.append(path)
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", count_output_mkdir)
    backend = storages["archive"]
    assert isinstance(backend, ArchiveStorage)
    restored = backend.restore(name, recorded=False)
    assert restored == output
    assert restored.read_bytes() == payload
    assert len(output_mkdirs) == (0 if directory_exists else 1)


def test_recorded_metadata_needs_no_remote_access(snapshot, settings, tmp_path):
    # A real filesystem with a regular file where the bucket directory should
    # be causes any attempted listing or open underneath it to fail.
    blocked = tmp_path / "unavailable"
    blocked.write_bytes(b"not a directory")
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": blocked}},
    }
    storage = storages["archive"]
    root = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    name = f"{root}/title/title.txt"
    File.objects.bulk_create([File(snapshot=snapshot, path=name, size=12)])
    assert storage.exists(name) and storage.size(name) == 12
    assert root.partition("/")[0] in storage.listdir("")[0]
    for hidden in (".persona", ".abx-dl"):
        (snapshot.output_dir / hidden).mkdir(parents=True, exist_ok=True)
        File.objects.bulk_create([File(snapshot=snapshot, path=f"{root}/{hidden}/private.txt", size=1)])
        assert hidden not in storage.listdir(root)[0]
    assert "title" in storage.listdir(root)[0]
    assert storage.listdir(f"{root}/title")[1] == ["title.txt"]
    assert not storage.exists(f"{root}/unknown.txt")
    assert storage.save(name, ContentFile(b"local")) == name
    assert storage.size(name) == 5
    with storage.open(name) as local:
        assert local.read() == b"local"
    assert blocked.read_bytes() == b"not a directory"


def test_storage_alias_stays_within_snapshot(snapshot):
    from django.core.exceptions import SuspiciousFileOperation
    from archivebox.storage.s3 import linked_snapshot

    root = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    domain = snapshot.output_dir.parent.name
    new_date = f"20261009/{domain}/{snapshot.pk}"
    assert linked_snapshot(root, f"../../{new_date}") == f"{root.rsplit('/', 3)[0]}/{new_date}"
    for target in (
        f"../../../../another/snapshots/{new_date}",
        f"../../20261009/other.host/{snapshot.pk}",
        "../../20261009/host/invalid",
        "/absolute",
        "../private",
    ):
        with pytest.raises(SuspiciousFileOperation):
            linked_snapshot(root, target)


def test_remote_track_metadata_preview(admin_client, snapshot, settings, tmp_path):
    from django.urls import reverse

    from archivebox.storage.workers import reconcile
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    output = snapshot.output_dir / "ytdlp/Much_Ado_About_Money.info.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    info = {"title": "Much Ado About Money", "series": "Art of Accomplishment"}
    output.write_text(json.dumps(info))
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="ytdlp",
        status="succeeded",
        output_files={output.name: {"size": output.stat().st_size}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storages["archive"], {})
    assert (bucket / output.relative_to(CONSTANTS.ARCHIVE_DIR)).read_bytes() == output.read_bytes()
    output.unlink()
    url = reverse("admin:core_snapshot_preview", args=(snapshot.pk, "ytdlp", output.name), query={"metadata": 1})
    response = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json() == info
    assert response["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("symlink", [False, True])
def test_read_after_capture_moves_to_another_machine(snapshot, client, settings, tmp_path, symlink):
    from django.utils import timezone
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.machine.models import Machine, Process

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Equal lengths reproduce the stale read even when HEAD looks correct.
    old, current = snapshot.url.encode(), snapshot.url.upper().encode()
    assert old != current
    if symlink:
        path.with_name("previous.txt").write_bytes(old)
        path.symlink_to("previous.txt")
    else:
        path.write_bytes(old)
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    remote = bucket / name
    remote.parent.mkdir(parents=True)
    hook = Process.objects.create(machine=Machine.current(), process_type="hook", status="exited", started_at=timezone.now())
    if symlink:
        remote.with_name("current.txt").write_bytes(current)
        remote.symlink_to("current.txt")
    else:
        remote.write_bytes(current)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="title",
        process=hook,
        status="succeeded",
        start_ts=hook.started_at,
        end_ts=timezone.now(),
    )
    assert snapshot.seal()
    entry = File.objects.create(snapshot=snapshot, archiveresult=result, path=name)
    host = get_snapshot_host(str(snapshot.pk))
    url = "/title/title.txt?raw=1"
    response = client.get(url, HTTP_HOST=host, HTTP_RANGE="bytes=0-4")
    assert response.status_code == 206
    assert b"".join(response.streaming_content) == current[:5]
    response = client.get(url, HTTP_HOST=host)
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == current
    assert path.read_bytes() == old and remote.read_bytes() == current
    entry.refresh_from_db()
    assert entry.process_id == hook.pk


@pytest.mark.django_db(transaction=True)
def test_cloud_snapshot_uses_catalog_for_range_head_and_directory(snapshot, client, settings, tmp_path):
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import reconcile

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    original = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    output = snapshot.output_dir / "screenshot/screenshot.png"
    output.parent.mkdir(exist_ok=True, parents=True)
    output.write_bytes(original)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_files={"screenshot.png": {"size": len(original)}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storages["archive"], {})
    remote = tmp_path / "bucket" / output.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert remote.read_bytes() == original
    output.unlink()
    output.parent.rmdir()
    host = get_snapshot_host(str(snapshot.id))
    url = "/screenshot/screenshot.png?raw=1"
    response = client.head(url, HTTP_HOST=host)
    assert response.status_code == 200 and int(response["Content-Length"]) == len(original)
    folded = client.get("/Screenshot/SCREENSHOT.png?raw=1", HTTP_HOST=host, HTTP_RANGE="bytes=9-79")
    assert folded.status_code == 206 and b"".join(folded.streaming_content) == original[9:80]
    assert not output.parent.exists()
    zip_head = client.head("/screenshot/?files=1&download=zip", HTTP_HOST=host)
    assert zip_head.status_code == 200 and zip_head.has_header("Last-Modified") and not output.parent.exists()
    listing = client.get("/screenshot/?files=1", HTTP_HOST=host)
    assert listing.status_code == 200 and b"screenshot.png" in listing.content
    response = client.get(url, HTTP_HOST=host, HTTP_RANGE="bytes=9-79")
    assert response.status_code == 206
    assert b"".join(response.streaming_content) == original[9:80]
    assert not output.exists()
    from archivebox.storage.backends import restore_snapshot

    # Old manifests can retain entries for transient files. A stale entry
    # must not prevent downloading the remaining directory.
    missing = (output.parent / "old.txt").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.bulk_create([File(snapshot=snapshot, path=missing, size=3)])
    import io
    import zipfile

    # Neither building the response nor abandoning it before iteration
    # should download the directory into the cache.
    archive = client.get("/screenshot/?files=1&download=zip", HTTP_HOST=host)
    assert archive.status_code == 200
    archive.close()
    assert not output.parent.exists()
    archive = client.get("/screenshot/?files=1&download=zip", HTTP_HOST=host)
    assert archive.status_code == 200 and not output.parent.exists()
    with zipfile.ZipFile(io.BytesIO(b"".join(archive.streaming_content))) as saved:
        assert saved.namelist() == ["screenshot/screenshot.png"]
        assert saved.read("screenshot/screenshot.png") == original
    assert output.read_bytes() == original
    output.unlink()

    local = output.parent / "local.txt"
    local.write_bytes(b"local")
    for relative in [".hidden/hidden.txt", "linked/sibling.txt"]:
        name = (output.parent / relative).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
        File.objects.bulk_create([File(snapshot=snapshot, path=name, size=3)])
        target = tmp_path / "bucket" / name
        target.parent.mkdir(parents=True)
        target.write_bytes(b"abc")
    sibling = snapshot.output_dir / "sibling"
    sibling.mkdir()
    (output.parent / "linked").symlink_to(sibling, target_is_directory=True)
    archive = client.get("/screenshot/?files=1&download=zip", HTTP_HOST=host)
    assert archive.status_code == 200 and not output.exists()
    with zipfile.ZipFile(io.BytesIO(b"".join(archive.streaming_content))) as saved:
        assert saved.read("screenshot/screenshot.png") == original
        assert saved.read("screenshot/local.txt") == b"local"
        assert sorted(saved.namelist()) == ["screenshot/local.txt", "screenshot/screenshot.png"]
    assert not (output.parent / ".hidden").exists()
    assert not (sibling / "sibling.txt").exists()
    (output.parent / "linked").unlink()
    output.unlink()
    restore_snapshot(snapshot)
    assert output.read_bytes() == original


def test_restart_skips_completed_files_after_partial_failure(snapshot, settings, tmp_path, caplog):
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    root = snapshot.output_dir / "wget"
    root.mkdir(parents=True, exist_ok=True)
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.mkdir(parents=True)
    (root / "one").write_bytes(b"new")
    # Use a destination symlink to force a real transfer failure. Regular
    # files at the requested key now get replaced on the first pass.
    (remote / "previous").write_bytes(b"old")
    (remote / "one").symlink_to("previous")
    (root / "two").write_bytes(b"two")
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    assert "FileExistsError" in caplog.text
    assert (remote / "one").read_bytes() == b"old"
    assert (remote / "two").read_bytes() == b"two"
    (remote / "one").unlink()
    # Previously completed objects can be offline during a restart.
    (remote / "two").rename(remote / "saved")
    (remote / "two").mkdir()
    caplog.clear()
    reconcile(storage, {})
    assert "Upload failed" not in caplog.text
    assert (remote / "one").read_bytes() == b"new"
    (root / "two").write_bytes(b"new")
    reconcile(storage, {})
    assert "Upload failed" in caplog.text


@pytest.mark.parametrize("local_link", [True, False])
@pytest.mark.parametrize("local_target", [True, False])
def test_restore_preserves_link_across_nodes(snapshot, settings, tmp_path, client, local_link, local_target):
    import os

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    root = snapshot.output_dir
    body = root / "wget/archivebox.io/notebook.svg"
    body.parent.mkdir(parents=True)
    data = (Path(__file__).parent / "fixtures/site-navigation/notebook.svg").read_bytes()
    body.write_bytes(data)
    link = root / "readability/images/archivebox.io/notebook"
    link.parent.mkdir(parents=True)
    target = os.path.relpath(body, link.parent)
    link.symlink_to(target)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    from archivebox.storage.backends import archive_storage

    storage = archive_storage()
    reconcile(storage, {})
    name = link.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    (bucket / name if local_link else link).unlink()
    (bucket / body.relative_to(CONSTANTS.ARCHIVE_DIR) if local_target else body).unlink()
    # Exercise the real range reader first. A full restore before the
    # request would conceal mixed local/remote failures on media seeks.
    response = client.get(
        "/" + link.relative_to(root).as_posix(),
        {"raw": "1"},
        HTTP_HOST=get_snapshot_host(str(snapshot.id)),
        HTTP_RANGE="bytes=12-33",
    )
    assert response.status_code == 206
    assert b"".join(response.streaming_content) == data[12:34]
    assert storage.restore(name) == link
    assert os.readlink(link) == target
    assert link.samefile(body) and link.read_bytes() == data
    response = client.get(
        "/" + link.relative_to(root).as_posix(),
        HTTP_HOST=get_snapshot_host(str(snapshot.id)),
        HTTP_SEC_FETCH_DEST="image",
    )
    assert response.status_code == 200
    assert response["Content-Type"].split(";")[0] == "image/svg+xml"
    assert b"".join(response.streaming_content) == data


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("symlink", [False, True])
def test_delayed_upload_uses_the_last_capture_process(snapshot, settings, tmp_path, symlink):
    import os
    from django.utils import timezone
    from archivebox.machine.models import Machine, Process
    from archivebox.storage.workers import prepare_rerun, reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    root = snapshot.output_dir
    path = root / "wget/index.html"
    path.parent.mkdir(parents=True)
    pages = [path.parent / name for name in ("first.html", "second.html")]
    for page, url in zip(pages, [snapshot.url, "https://archivebox.io/"], strict=True):
        page.write_text(url)
    if symlink:
        path.symlink_to(pages[0].name)
    else:
        path.write_bytes(pages[0].read_bytes())
    hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited")
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        process=hook,
        status="succeeded",
        output_files={"index.html": {"size": path.stat().st_size}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    remote = bucket / name
    assert remote.read_bytes() == pages[0].read_bytes()
    prepare_rerun(snapshot)
    result.process = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited")
    # Use a child process like a real hook. An immediate in-process
    # write on Linux can receive a ctime from before start_ts, correctly
    # disqualifying that inode from replacing an existing object.
    import subprocess
    import sys

    result.start_ts = timezone.now()
    path.unlink()
    write = "output.symlink_to(page.name)" if symlink else "output.write_bytes(page.read_bytes())"
    subprocess.run(
        [
            sys.executable,
            "-c",
            f"from pathlib import Path; import sys; output, page = map(Path, sys.argv[1:]); {write}",
            str(path),
            str(pages[1]),
        ],
        check=True,
    )
    result.end_ts = timezone.now()
    assert result.start_ts.timestamp() <= path.lstat().st_ctime_ns / 1e9 <= result.end_ts.timestamp()
    result.output_files = {"index.html": {"size": path.stat().st_size}}
    result.save()
    snapshot.write_index_jsonl()
    # The first capture finishes uploading after the second hook exits.
    # Its storage timestamp is newer, even though its contents are older.
    remote.unlink()
    if symlink:
        remote.symlink_to(pages[0].name)
    else:
        remote.write_bytes(pages[0].read_bytes())
    assert remote.lstat().st_mtime_ns > result.start_ts.timestamp() * 1e9
    reconcile(storage, {})
    assert remote.read_bytes() == pages[1].read_bytes()
    if symlink:
        assert os.readlink(remote) == pages[1].name
    entry = File.objects.get(snapshot=snapshot, path=name)
    assert entry.process_id == result.process_id
    assert entry.size == pages[1].stat().st_size
    # A later upload also replaces the content, but is not a new capture.
    path.unlink()
    if symlink:
        path.symlink_to(pages[0].name)
    else:
        path.write_bytes(pages[0].read_bytes())
    reconcile(storage, {})
    assert remote.read_bytes() == path.read_bytes() == pages[0].read_bytes()
    if symlink:
        assert os.readlink(remote) == pages[0].name
    assert File.objects.get(pk=entry.pk).process_id == result.process_id


def test_reconcile_heals_previous_upload_after_target_eviction(snapshot, settings, tmp_path, client):
    import os

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 0
    storage = storages["archive"]
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    root = snapshot.output_dir
    original = (Path(__file__).parent / "fixtures/site-navigation/notebook.svg").read_bytes()
    body = root / "wget/archivebox.io/notebook.svg"
    body.parent.mkdir(parents=True)
    body.write_bytes(original)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        status="succeeded",
        output_files={"archivebox.io/notebook.svg": {"size": len(original)}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    reconcile(storage, {}, max_bytes=1, min_age=0)
    assert not body.exists()
    # Reproduce the old worker's exact failure state. The index is already
    # published and the only remaining local reference is a dangling symlink.
    alias = root / "readability/images/archivebox.io/notebook"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(os.path.relpath(body, alias.parent))
    assert alias.is_symlink() and not alias.exists()
    hidden = root / ".well-known/.archivebox-receipt"
    hidden.parent.mkdir()
    hidden.write_bytes(original)
    (root / ".empty").touch()
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    # Replacing a previous copy must not strand unrelated symlinks.
    (root / "notes.txt").write_text(snapshot.url)
    (remote / "notes.txt").write_text(snapshot.url + "\n")
    before = (remote / "notes.txt").read_bytes()
    assert before != (root / "notes.txt").read_bytes()
    reconcile(storage, {})
    assert (remote / "notes.txt").read_bytes() == (root / "notes.txt").read_bytes()
    assert (remote / ".empty").read_bytes() == b""
    assert (remote / hidden.relative_to(root)).read_bytes() == original
    assert (remote / alias.relative_to(root)).read_bytes() == original
    reconcile(storage, {})
    entry = File.objects.get(snapshot=snapshot, path=alias.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix())
    assert (entry.size, entry.mimetype) == (len(original), "image/svg+xml")
    alias.unlink()
    response = client.get(
        "/" + alias.relative_to(root).as_posix(),
        HTTP_HOST=get_snapshot_host(str(snapshot.id)),
        HTTP_SEC_FETCH_DEST="image",
    )
    assert response.status_code == 200
    assert response["Content-Type"].split(";")[0] == "image/svg+xml"
    assert b"".join(response.streaming_content) == original
    assert not body.exists()


def test_uploaded_relative_links_open_after_local_eviction(snapshot, settings, tmp_path, client):
    import os

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    root = snapshot.output_dir
    original = (Path(__file__).parent / "fixtures/site-navigation/notebook.svg").read_bytes()
    body = root / "responses/all/notebook.svg"
    body.parent.mkdir(parents=True)
    body.write_bytes(original)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="responses",
        status="succeeded",
        output_files={"all/notebook.svg": {"size": len(original)}},
    )
    # Both a producer's URL alias and a different plugin's nested reference
    # must still work on a web host that has never seen the local tree.
    direct = root / "responses/image/archivebox.io/notebook"
    direct.parent.mkdir(parents=True)
    image = root / "readability/images/archivebox.io/assets/notebook"
    image.parent.mkdir(parents=True)
    direct.symlink_to(os.path.relpath(body, direct.parent))
    image.symlink_to(os.path.relpath(direct, image.parent))
    private = root / ".persona/social-card.png"
    private.parent.mkdir()
    private.write_bytes(original)
    outside = tmp_path / "social-card.png"
    outside.write_bytes(original)
    for name, target in (("private", private), ("outside", outside), ("loop", image.parent / "loop"), ("missing", root / "missing")):
        (image.parent / name).symlink_to(os.path.relpath(target, image.parent))
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    storage = storages["archive"]
    reconcile(storage, {})
    remote = bucket / root.relative_to(CONSTANTS.ARCHIVE_DIR)
    for name in ("private", "outside", "loop", "missing"):
        # Mirror even broken symlinks as symlink text. Never dereference them
        # into readable copies of unrelated files or private browser state.
        marker = remote / image.parent.relative_to(root) / (name + ".rclonelink")
        assert marker.read_text() == os.readlink(image.parent / name)
        assert not (marker.parent / name).exists()
    assert os.readlink(remote / image.relative_to(root)) == os.readlink(image)
    for path in (direct, image):
        assert path.is_symlink()
        assert File.objects.get(snapshot=snapshot, path=path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()).size == len(original)
    reconcile(storage, {}, max_bytes=1, min_age=0)
    assert not body.exists()
    assert not direct.is_symlink()
    assert not image.is_symlink()
    # Rescanning the bucket after losing storage_file rows must restore
    # both aliases and their MIME type, never expose a marker as content.
    from archivebox.storage.maintenance import rescan_snapshot

    for path in (image, direct):
        File.objects.filter(snapshot=snapshot, path=path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()).delete()
        stored = remote / path.relative_to(root)
        contents = os.fsencode(os.readlink(stored))
        stored.unlink()
        stored.with_name(stored.name + ".rclonelink").write_bytes(contents)
    rescan_snapshot(snapshot, storage)
    assert not File.objects.filter(snapshot=snapshot, path__endswith=".rclonelink").exists()
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 0
    for path in (image, direct):
        entry = File.objects.get(snapshot=snapshot, path=path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix())
        assert (entry.size, entry.mimetype) == (len(original), "image/svg+xml")
        url = "/" + path.relative_to(root).as_posix() + "?raw=1"
        response = client.get(url, HTTP_HOST=get_snapshot_host(str(snapshot.id)), HTTP_RANGE="bytes=12-33")
        assert response.status_code == 206
        assert b"".join(response.streaming_content) == original[12:34]
        response = client.get(url, HTTP_HOST=get_snapshot_host(str(snapshot.id)), HTTP_SEC_FETCH_DEST="image")
        assert response.status_code == 200
        assert response["Content-Type"].split(";")[0] == "image/svg+xml"
        assert b"".join(response.streaming_content) == original


def test_cache_reclaims_uploaded_sealed_outputs_without_remote_io(snapshot, settings, tmp_path, client):
    import os

    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    original = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    output = snapshot.output_dir / "screenshot/Preview.png"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(original)
    # Like responses/, browse the same body by URL and by resource type.
    aliases = [output.parent / "site/preview", output.parent / "images/site/preview"]
    for alias in aliases:
        alias.parent.mkdir(parents=True)
        alias.symlink_to(os.path.relpath(output, alias.parent))
    other = output.parent / "site/metadata"
    other.symlink_to("../../index.jsonl")
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_files={"Preview.png": {"size": len(original)}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    remote = bucket / output.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert remote.read_bytes() == output.read_bytes() == original
    from archivebox.storage.workers import checkpoint_path, read_checkpoint

    assert read_checkpoint(checkpoint_path(storage, snapshot))["screenshot/Preview.png"][-1] == hashlib.sha256(original).hexdigest()
    reconcile(storage, {}, max_bytes=1)
    assert output.exists()
    assert all(alias.read_bytes() == original for alias in aliases)
    # Make the bucket unreachable after the upload. Completed files need
    # neither a HEAD nor a GET to repeat the command or reclaim local space.
    from archivebox.storage.workers import upload

    offline = bucket.rename(tmp_path / "offline")
    bucket.touch()
    upload("snapshot", snapshot.pk)
    snapshot.config = {**snapshot.config, "RETRY_PLUGINS": ["screenshot"]}
    snapshot.save(update_fields=["config"])
    reconcile(storage, {}, max_bytes=1, min_age=0)
    assert output.exists()
    del snapshot.config["RETRY_PLUGINS"]
    snapshot.save(update_fields=["config"])
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    # A worker can restart before the scan reaches the crawl directories.
    # Reclaim verified outputs as soon as the scanned subset exceeds budget.
    snapshot.crawl.output_dir.mkdir(parents=True, exist_ok=True)
    with CaptureQueriesContext(connection) as queries:
        reconcile(storage, {}, max_bytes=1, min_age=0)
    assert not output.exists()
    assert all(not alias.is_symlink() for alias in aliases)
    assert not (output.parent / "images").exists()
    assert other.is_symlink() and other.is_file()
    sql = [query["sql"] for query in queries]
    eviction = next(i for i, q in enumerate(sql) if 'FROM "storage_file"' in q and '"storage_file"."id" =' in q)
    assert eviction < next(i for i, q in enumerate(sql) if 'FROM "crawls_crawl"' in q)
    assert "screenshot/Preview.png" not in read_checkpoint(checkpoint_path(storage, snapshot))
    bucket.unlink()
    offline.rename(bucket)
    assert remote.read_bytes() == original
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = len(original) * 2
    host = get_snapshot_host(str(snapshot.id))
    url = "/SCREENSHOT/preview.png?raw=1"
    response = client.head(url, HTTP_HOST=host)
    assert response.status_code == 200 and int(response["Content-Length"]) == len(original)
    response = client.get(url, HTTP_HOST=host, HTTP_RANGE="bytes=12-33")
    assert response.status_code == 206 and b"".join(response.streaming_content) == original[12:34]
    assert not output.exists()
    response = client.get(url, HTTP_HOST=host)
    assert response.status_code == 200 and b"".join(response.streaming_content) == original
    assert output.read_bytes() == original


def test_eviction_rechecks_snapshot_and_catalog_together(snapshot, settings, tmp_path, django_assert_num_queries):
    import time

    from archivebox.storage.workers import checkpoint_path, read_checkpoint, reconcile, save_checkpoint, trim_snapshot

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    root = snapshot.output_dir / "screenshot"
    root.mkdir(parents=True, exist_ok=True)
    image = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    files = {"screenshot.json": b'{"height": 630}', "screenshot.png": image}
    for name, data in files.items():
        (root / name).write_bytes(data)
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_files={name: {"size": len(data)} for name, data in files.items()},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    checkpoint = checkpoint_path(storage, snapshot)
    # A rerun queued after the full scan must still protect both local files.
    snapshot.config = {"RETRY_PLUGINS": ["screenshot"]}
    snapshot.save(update_fields=["config"])
    assert trim_snapshot(storage, snapshot.pk, checkpoint, len(image), time.time()) == 0
    assert all((root / name).read_bytes() == data for name, data in files.items())
    snapshot.config = {}
    snapshot.save(update_fields=["config"])
    # Checkpoints keep the original POSIX bytes even when the current
    # filesystem cannot represent the truncated wget name (e.g. APFS).
    import os

    completed = read_checkpoint(checkpoint)
    native = os.fsdecode(b"wget/" + b"x" * 233 + b"\xf2\x9f\x80.html")
    completed[native] = completed["screenshot/screenshot.png"]
    save_checkpoint(checkpoint, completed)
    # Load the snapshot, its files and one final eligibility check for the
    # largest output. Reclaiming it alone satisfies this pass's excess.
    with django_assert_num_queries(3) as queries:
        assert trim_snapshot(storage, snapshot.pk, checkpoint, len(image), time.time()) == len(image)
    # Enumerate only local candidates. The ownership join belongs on the
    # final recheck so a snapshot with many hooks needs only one index scan.
    assert '"storage_file"."path" IN' in queries[1]["sql"]
    assert '"core_archiveresult"' not in queries[1]["sql"]
    assert '"core_archiveresult"."snapshot_id" =' in queries[-1]["sql"]
    # Without the primary key, each output can scan every sibling again.
    assert '"storage_file"."id" =' in queries[-1]["sql"].partition(" WHERE ")[2]
    assert not (root / "screenshot.png").exists()
    assert (root / "screenshot.json").read_bytes() == files["screenshot.json"]
    assert "screenshot/screenshot.png" not in read_checkpoint(checkpoint)
    assert native in read_checkpoint(checkpoint)
    # A path still in the checkpoint cannot authorize eviction if its result
    # now belongs to another snapshot, even when the contents match exactly.
    other = type(snapshot).objects.create(crawl=snapshot.crawl, url="https://www.postgresql.org/docs/current/")
    result = ArchiveResult.objects.create(snapshot=other, plugin="screenshot", status="succeeded")
    name = (root / "screenshot.json").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    assert File.objects.filter(snapshot=snapshot, path=name).update(archiveresult=result) == 1
    assert trim_snapshot(storage, snapshot.pk, checkpoint, 1, time.time()) == 0
    assert (root / "screenshot.json").read_bytes() == files["screenshot.json"]
    assert "screenshot/screenshot.json" in read_checkpoint(checkpoint)
    for name, data in files.items():
        assert (bucket / (root / name).relative_to(CONSTANTS.ARCHIVE_DIR)).read_bytes() == data


def test_eviction_keeps_a_concurrent_replacement(tmp_path):
    from django_filesystem_migrations.files import remove_uploaded

    output = tmp_path / "title.txt"
    output.write_bytes(b"old")
    before = output.lstat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new")
    replacement.replace(output)
    assert not remove_uploaded(output, before, hashlib.sha256(b"old").hexdigest())
    assert output.read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [output]


def test_snapshot_reuses_catalog_for_fallbacks_and_directory(snapshot, settings, tmp_path, django_assert_num_queries):
    from django.test import RequestFactory
    from archivebox.storage.files import directory_entries, recorded_output

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    root = snapshot.output_dir
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.bulk_create(
        [
            File(snapshot=snapshot, path=f"{prefix}/wget/Café.html", size=11),
            File(snapshot=snapshot, path=f"{prefix}/wget/CAFÉ.html", size=23),
        ],
    )
    request = RequestFactory().head("/wget/")
    with django_assert_num_queries(2):
        assert recorded_output(request, snapshot, root, "wget/missing.html") is None
    with django_assert_num_queries(0):
        assert recorded_output(request, snapshot, root, "WGET/café.HTML", case_sensitive=True) is None
        folded = recorded_output(request, snapshot, root, "WGET/café.HTML")
        exact = recorded_output(request, snapshot, root, "wget/Café.html")
        directory = recorded_output(request, snapshot, root, "WGET")
        assert folded and folded[0] == "wget/CAFÉ.html"
        assert exact and exact[1].st_size == 11
        assert directory and directory[0] == "wget"
        entries = {path.name: info.st_size for path, info in directory_entries(request, snapshot, root / "wget", [])}
    assert entries == {"Café.html": 11, "CAFÉ.html": 23}
    assert not (tmp_path / "bucket").exists()


def test_cold_snapshot_folds_unicode_keys_for_ascii_requests(snapshot, settings, client, tmp_path):
    from archivebox.core.routes_util import get_snapshot_host

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    prefix = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    # Force the large-inventory lookup. The Kelvin sign folds to ASCII k.
    names = ["K.txt", *[f"{i}.txt" for i in range(100)]]
    File.objects.bulk_create([File(snapshot=snapshot, path=f"{prefix}/wget/{name}", size=27) for name in names])
    response = client.head("/wget/k.txt?raw=1", HTTP_HOST=get_snapshot_host(str(snapshot.id)))
    assert response.status_code == 200 and int(response["Content-Length"]) == 27
    assert not (tmp_path / "bucket").exists()


def test_s3_listing_timestamp_decoder_preserves_object_versions():
    from datetime import UTC, datetime
    from botocore.utils import parse_timestamp
    from archivebox.storage.s3 import ArchiveS3Storage

    # B2 disables conditional creates. Its listings and AWS listings must
    # still feed the same precise replacement and conflict checks.
    for endpoint in (None, "https://s3.us-west-002.backblazeb2.com"):
        storage = ArchiveS3Storage(bucket_name="archivebox", endpoint_url=endpoint)
        session = storage._create_session()
        parser = session._session.get_component("response_parser_factory").create_parser("rest-xml")
        for stamp in ("2026-12-19T11:05:46.465Z", "2026-12-19T11:05:46.465123Z", "2026-12-19T11:05:46Z"):
            modified = parser._timestamp_parser(stamp)
            assert modified == parse_timestamp(stamp)
            assert modified.tzinfo is UTC
        assert parser._timestamp_parser("2026-12-19T11:05:46.465Z") == datetime(2026, 12, 19, 11, 5, 46, 465000, tzinfo=UTC)
        # HEAD/GET responses use HTTP dates. Other SDK protocols accept epochs.
        for stamp in ("Sat, 19 Dec 2026 11:05:46 GMT", "2026-12-19T12:05:46.465+01:00", 1797678346):
            assert parser._timestamp_parser(stamp) == parse_timestamp(stamp)
        with pytest.raises(ValueError):
            parser._timestamp_parser("2026-12-32T11:05:46.465Z")


@pytest.mark.parametrize(
    ("endpoint", "override", "conditional"),
    [
        (None, None, True),
        ("https://s3.us-west-002.backblazeb2.com", None, False),
        ("https://s3.eu-central-003.backblazeb2.com:443/", None, False),
        ("https://s3.us-west-002.backblazeb2.com.example.org", None, True),
        ("http://minio:9000", None, True),
        ("https://storage.example.org", False, False),
        ("https://s3.eu-central-003.backblazeb2.com", True, True),
    ],
)
def test_s3_signs_create_only_on_object_publication(snapshot, endpoint, override, conditional):
    from secrets import token_hex
    from urllib.parse import parse_qs, urlsplit

    from botocore.config import Config
    from archivebox.storage.s3 import ArchiveS3Storage

    # Exercise the real SDK signing pipeline offline. Only the final multipart
    # request publishes an object, so individual parts must remain retryable.
    storage = ArchiveS3Storage(
        bucket_name="archivebox",
        region_name="us-east-1",
        access_key=token_hex(12),
        secret_key=token_hex(24),
        endpoint_url=endpoint,
        if_none_match=override,
        client_config=Config(signature_version="s3v4"),
    )
    client = storage.bucket.meta.client
    key = (snapshot.output_dir / "wget/index.html").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    # Preparing a new UUID prefix and resolving its first key must also work
    # offline. In particular, neither operation needs a remote link probe.
    prefix = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    assert storage.existing_outputs(prefix, new=True) == set()
    assert storage._normalize_name(key) == key
    # Repeated access keeps the hot root while older entries rotate out.
    root = prefix.rstrip("/")
    for i in range(4095):
        storage._remember_root(str(i), str(i))
    assert storage.snapshot_root(root) == root
    storage._remember_root("4095", "4095")
    assert root in storage._snapshot_roots and "0" not in storage._snapshot_roots
    params = {"Bucket": storage.bucket_name, "Key": key}

    def signed_headers(operation, **extra):
        url = client.generate_presigned_url(operation, Params={**params, **extra})
        return parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"][0].split(";")

    assert ("if-none-match" in signed_headers("put_object")) is conditional
    assert ("if-none-match" in signed_headers("complete_multipart_upload", UploadId=token_hex())) is conditional
    assert "if-match" in signed_headers("put_object", IfMatch=token_hex())
    assert "if-none-match" not in signed_headers("create_multipart_upload")
    assert "if-none-match" not in signed_headers("upload_part", UploadId=token_hex(), PartNumber=1)


def test_backfilled_file_keeps_manifest_size_without_bytes(snapshot):
    path = snapshot.output_dir / "title/title.txt"
    name = path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.bulk_create([File(snapshot=snapshot, path=name, size=27)])
    entry = File.objects.get(snapshot=snapshot, path=name)
    entry.save()
    entry.refresh_from_db()
    assert entry.size == 27 and not path.exists()


def test_local_open_preserves_missing_file_error(snapshot, settings):
    settings.STORAGES = {**settings.STORAGES, "archive_remote": {"BACKEND": "django.core.files.storage.MissingStorage"}}
    name = (snapshot.output_dir / "wget/missing.html").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    with pytest.raises(FileNotFoundError):
        storages["archive"].open(name, "r+b")


def test_late_outputs_share_one_upload_batch_across_checkpointed_files(snapshot, settings, tmp_path):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.storage.workers import local_outputs, upload_capture

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    root = snapshot.output_dir
    responses = root / "responses"
    responses.mkdir(parents=True, exist_ok=True)
    for i in range(160):
        (responses / f"{i}.txt").write_text(f"{snapshot.url} {i}")
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    assert upload_capture(snapshot, storage)
    # Use the real filesystem's traversal order. Three changed files span
    # three pages of entries, but only one page of outstanding transfers.
    assert isinstance(storage, ArchiveStorage)
    names = [name for name, _ in local_outputs(root, Path(storage.location)) if "/responses/" in name]

    def publish(changed):
        for name in changed:
            (bucket / name).unlink()
            with Path(storage.path(name)).open("a") as output:
                output.write(snapshot.url)
        with CaptureQueriesContext(connection) as queries:
            assert upload_capture(snapshot, storage)
        for name in changed:
            assert (bucket / name).read_bytes() == Path(storage.path(name)).read_bytes()
        return [q["sql"] for q in queries if 'FROM "core_snapshot"' in q["sql"] and "retry_at" in q["sql"]]

    single = publish(names[:1])
    assert single
    assert len(publish([names[0], names[75], names[150]])) == len(single)


def test_worker_retries_without_another_seal(snapshot, settings, tmp_path):
    import os

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.storage.workers import checkpoint_path, read_checkpoint, reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    local = snapshot.output_dir / "title/title.txt"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(snapshot.url)
    other = local.with_name("description.txt")
    other.write_text("First version")
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    remote = bucket / local.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.parent.mkdir(parents=True)
    # A destination link stays blocked until its owner removes it.
    remote.with_suffix(".saved").write_text(snapshot.url.upper())
    remote.symlink_to(remote.with_suffix(".saved").name)
    storage = storages["archive"]
    verified, retry = {}, set()
    since = reconcile(storage, verified, retry=retry)
    checkpoint = checkpoint_path(storage, snapshot)
    published = remote.with_name(other.name)
    assert published.read_bytes() == other.read_bytes()
    assert "title/title.txt" not in read_checkpoint(checkpoint)

    # A rejected object must still be checked, but it has no new progress
    # to persist. Keep the original open so an inode cannot be reused.
    with checkpoint.open("rb") as previous, CaptureQueriesContext(connection) as queries:
        since = reconcile(storage, verified, since=since, retry=retry)
        assert checkpoint.stat().st_ino == os.fstat(previous.fileno()).st_ino
    # A conflict with one object should not transfer every sibling's path
    # twice from a remote PostgreSQL server on each reconciliation.
    catalog_reads = [q["sql"] for q in queries if 'FROM "storage_file"' in q["sql"] and '"storage_file"."path"' in q["sql"]]
    assert len(catalog_reads) == 1
    assert '"storage_file"."size"' in catalog_reads[0] and '"storage_file"."mimetype"' in catalog_reads[0]
    # A retry of an already registered file should read only pending paths.
    # The unrelated response bodies can have thousands of catalog entries.
    assert '"storage_file"."path" IN' in catalog_reads[0]
    assert "title/title.txt" in catalog_reads[0] and "title/description.txt" not in catalog_reads[0]
    assert not any('"core_archiveresult"."output_files"' in q["sql"] for q in queries)
    assert (type(snapshot), snapshot.pk) in retry and remote.read_text() == snapshot.url.upper()
    # A late result can arrive before its bytes. Only the producer with
    # the actual file can publish the new catalog entry.
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="wget",
        status="succeeded",
        output_files={"page.html": {"size": 37}},
    )
    since = reconcile(storage, verified, since=since, retry=retry)
    assert not File.objects.filter(snapshot=snapshot, archiveresult=result).exists()
    (snapshot.output_dir / "wget").mkdir()
    (snapshot.output_dir / "wget/page.html").write_bytes(b"a" * 37)
    since = reconcile(storage, verified, since=since, retry=retry)
    assert File.objects.get(snapshot=snapshot, archiveresult=result).size == 37
    assert remote.read_text() == snapshot.url.upper()
    # A late file must make progress even while the conflict remains.
    late = local.with_name("late.txt")
    late.write_text("Another result")
    since = reconcile(storage, verified, since=since, retry=retry)
    assert remote.with_name(late.name).read_bytes() == late.read_bytes()
    assert "title/late.txt" in read_checkpoint(checkpoint)

    # Losing verification for a changed file must be persisted even if
    # there are no successful uploads in this pass.
    published.rename(published.with_suffix(".saved"))
    published.symlink_to(published.with_suffix(".saved").name)
    other.write_text("Updated version")
    since = reconcile(storage, verified, since=since, retry=retry)
    assert "title/description.txt" not in read_checkpoint(checkpoint)
    assert published.read_text() == "First version"
    published.unlink()
    remote.unlink()
    reconcile(storage, verified, since=since, retry=retry)
    assert not retry and remote.read_text() == snapshot.url
    assert published.read_bytes() == other.read_bytes()


def test_eviction_preserves_in_place_rewrite(tmp_path):
    import os
    from django_filesystem_migrations.files import remove_uploaded

    path = tmp_path / "title.txt"
    path.write_bytes(b"old")
    uploaded = path.stat()
    path.write_bytes(b"new")
    os.utime(path, ns=(uploaded.st_atime_ns, uploaded.st_mtime_ns))
    digest = hashlib.sha256(b"old").hexdigest()
    assert not remove_uploaded(path, uploaded, digest)
    # Even when all metadata matches, the recorded bytes must match too.
    assert not remove_uploaded(path, path.stat(), digest)
    assert path.read_bytes() == b"new"


def test_full_walk_prunes_missing_outputs(snapshot, settings, tmp_path):
    from archivebox.storage.workers import checkpoint_path, read_checkpoint, upload

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    checkpoint = checkpoint_path(storages["archive"], snapshot)
    assert "title/title.txt" in read_checkpoint(checkpoint)
    path.unlink()
    upload("snapshot", snapshot.pk)
    assert "title/title.txt" not in read_checkpoint(checkpoint)


def test_large_snapshot_keeps_exact_lookup_after_miss(snapshot, settings, tmp_path, django_assert_num_queries):
    from django.test import RequestFactory
    from archivebox.storage.files import recorded_output

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    root = snapshot.output_dir
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.bulk_create([File(snapshot=snapshot, path=f"{prefix}/wget/{i}.html", size=i) for i in range(4097)])
    request = RequestFactory().head("/wget/")
    assert recorded_output(request, snapshot, root, "wget/missing.html") is None
    with django_assert_num_queries(1) as queries:
        result = recorded_output(request, snapshot, root, "wget/4096.html")
        assert result and result[1].st_size == 4096
    assert "LIMIT 1" in queries[0]["sql"]


@pytest.mark.parametrize("component", ["paper\nsubtitle.pdf", "page\r\n01.png", "a%0A\tβ.pdf"])
def test_b2_round_trips_control_characters_in_paper_titles(snapshot, component):
    from archivebox.storage.s3 import ArchiveS3Storage

    storage = ArchiveS3Storage(
        bucket_name="archivebox",
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region_name="us-west-004",
    )
    root = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    storage.existing_outputs(root, new=True)
    path = f"papersdl/{component}"
    key = storage._normalize_name(root + path)
    assert key.startswith(root)
    assert not any(ord(c) < 32 for c in key)
    assert storage._listed_name(key.removeprefix(root)) == path
    # A literal percent escape can already exist as an independent B2 object.
    literal = root + "papersdl/paper%0Asubtitle.pdf"
    assert storage._normalize_name(literal) == literal != key
    assert storage._listed_name(literal) == literal


def test_b2_long_snapshot_keys_round_trip_without_changing_the_archive_path(snapshot):
    from archivebox.storage.s3 import ArchiveS3Storage

    storage = ArchiveS3Storage(bucket_name="archivebox", location="collection", endpoint_url="https://s3.us-west-004.backblazeb2.com")
    root = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    storage.existing_outputs(root, new=True)
    prefix = storage._normalize_name(root)
    # Include the collection prefix and count UTF-8 bytes, not Python characters.
    path = "wget/" + "café/" * 140
    path += "a" * (1024 - len((prefix + path).encode()))
    assert storage._normalize_name(root + path) == prefix + path
    long_path = path + "/image.jpg"
    key = storage._normalize_name(root + long_path)
    assert len(key.encode()) <= 1024
    assert key.startswith(prefix + ".abx-dl/")
    assert key != storage._normalize_name(root + long_path + "2")
    assert key != storage._normalize_name(root + long_path + storage.link_suffix)
    # A single late output can use a narrow LIST only if the alias is
    # visible under the same prefix. The 1024-byte key fits, its link does not.
    assert storage.listing_prefix(root, root + "index.jsonl") == root + "index.jsonl"
    assert storage.listing_prefix(root, root + path) == root
    assert storage.listing_prefix(root, root + long_path) == root
    assert storage.listing_prefix(root, root + "papersdl/title\nline.pdf") == root


def test_concurrent_uploads_share_client_without_sharing_replacement_hooks():
    from concurrent.futures import ThreadPoolExecutor
    from secrets import token_hex
    from threading import Barrier
    from urllib.parse import parse_qs, urlsplit
    from botocore.config import Config
    from archivebox.storage.s3 import ArchiveS3Storage

    storage = ArchiveS3Storage(
        bucket_name="archivebox",
        region_name="us-east-1",
        access_key=token_hex(12),
        secret_key=token_hex(24),
        client_config=Config(signature_version="s3v4"),
    )
    barrier = Barrier(4)

    def sign(index):
        barrier.wait()
        client = storage.transfer_client
        url = client.generate_presigned_url("put_object", Params={"Bucket": storage.bucket_name, "Key": str(index)})
        assert "if-none-match" in parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"][0].split(";")
        return client

    with ThreadPoolExecutor(max_workers=4) as pool:
        clients = list(pool.map(sign, range(4)))
    assert all(client is storage.transfer_client for client in clients)
    assert storage.bucket.meta.client is not storage.transfer_client


def test_storage_listing_reuses_transfer_client():
    from secrets import token_hex

    from botocore.exceptions import ParamValidationError
    from archivebox.storage.s3 import ArchiveS3Storage

    storage = ArchiveS3Storage(
        bucket_name="invalid bucket",
        region_name="us-east-1",
        access_key=token_hex(12),
        secret_key=token_hex(24),
    )
    # Exercise the real paginator through parameter validation. A LIST
    # must not allocate a second SDK session on each source sync thread.
    with pytest.raises(ParamValidationError, match="Invalid bucket name"):
        list(storage.iter_objects("sources/"))
    assert not hasattr(storage._connections, "connection")
    assert hasattr(storage, "_transfer_client")


@pytest.mark.django_db(transaction=True)
def test_cold_read_uses_a_published_file_while_other_outputs_upload(snapshot, settings, tmp_path):
    from threading import Event, Thread

    from archivebox.storage.backends import UploadPending, read_remote
    from archivebox.storage.workers import active_upload, upload_claim

    settings.ARCHIVE_STORAGE_UPLOAD = False
    assert snapshot.seal()
    key = f"core.snapshot:{snapshot.pk}"
    name = (snapshot.output_dir / "screenshot/screenshot.png").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    committed = tmp_path / "screenshot.png"
    staged = committed.with_suffix(".tmp")
    original = (Path(__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
    staged.write_bytes(original)
    first_miss = Event()
    published = Event()

    def publish():
        if first_miss.wait(5):
            staged.rename(committed)
            published.set()

    def open_output():
        try:
            return committed.open("rb")
        except FileNotFoundError:
            first_miss.set()
            assert published.wait(5)
            raise

    with upload_claim(snapshot):
        publish_thread = Thread(target=publish, daemon=True)
        publish_thread.start()
        try:
            with read_remote(name, open_output) as stream:
                assert stream.read() == original
            assert active_upload(key)
        finally:
            publish_thread.join(5)
        missing = committed.with_name("other.png")
        missing_name = name.replace("screenshot.png", "other.png")
        with pytest.raises(UploadPending):
            read_remote(missing_name, lambda: missing.open("rb"))

    with pytest.raises(FileNotFoundError):
        read_remote(missing_name, lambda: missing.open("rb"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("asgi", [False, True], ids=["wsgi", "asgi"])
def test_cold_snapshot_checks_non_range_backend_before_sending_headers(
    snapshot,
    settings,
    tmp_path,
    client,
    async_client,
    monkeypatch,
    asgi,
):
    from asgiref.sync import async_to_sync
    from django.core.files.storage import FileSystemStorage

    from archivebox.core.routes_util import get_snapshot_host

    bucket = tmp_path / "bucket"
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 0
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    original = (Path(__file__).parent / "fixtures/responsive-images/google-drive.wacz").read_bytes()
    output = snapshot.output_dir / "archivewebpage/archivewebpage.wacz"
    name = output.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    File.objects.bulk_create([File(snapshot=snapshot, path=name, size=len(original))])
    url = "/archivewebpage/archivewebpage.wacz?raw=1"
    host = get_snapshot_host(str(snapshot.pk))

    def request(method, ranged=False):
        headers = {"Host": host}
        if ranged:
            headers["Range"] = "bytes=4096-4159"
        if asgi:
            path, _, query_string = url.partition("?")
            return async_to_sync(async_client.request)(
                method=method,
                path=path,
                query_string=query_string,
                headers=[(key.lower().encode(), value.encode()) for key, value in headers.items()],
            )
        return client.generic(method, url, headers=headers)

    opened = []
    inner_open = getattr(FileSystemStorage, "_open")

    def record_open(storage, path, mode):
        if Path(storage.location) != bucket:
            return inner_open(storage, path, mode)
        handle = inner_open(storage, path, mode)
        opened.append(handle)
        return handle

    monkeypatch.setattr(FileSystemStorage, "_open", record_open)
    head = request("HEAD")
    assert head.status_code == 200
    assert int(head["Content-Length"]) == len(original)
    assert not opened
    missing = request("GET", ranged=True)
    assert missing.status_code == 404
    assert not missing.streaming
    assert not opened

    stored = bucket / name
    stored.parent.mkdir(parents=True)
    stored.write_bytes(original)
    response = request("GET", ranged=True)
    assert response.status_code == 206
    assert response["Content-Range"] == f"bytes 4096-4159/{len(original)}"
    assert len(opened) == 1 and not opened[0].closed
    assert response.is_async is asgi

    async def collect():
        return b"".join([chunk async for chunk in response.streaming_content])

    body = async_to_sync(collect)() if asgi else b"".join(response.streaming_content)
    assert body == original[4096:4160]
    response.close()
    assert opened[0].closed
    unconsumed = request("GET", ranged=True)
    assert unconsumed.status_code == 206
    assert len(opened) == 2 and not opened[1].closed
    unconsumed.close()
    assert opened[1].closed

    whole = request("GET")
    assert whole.status_code == 200
    assert int(whole["Content-Length"]) == len(original)
    assert len(opened) == 3
    assert opened[2].tell() == 64 * 1024 < len(original)
    whole.close()
    assert opened[2].closed
    assert not output.exists()


@pytest.mark.django_db(transaction=True)
def test_snapshot_previews_precede_bulk_uploads(snapshot):
    from archivebox.storage.workers import local_outputs

    # A single page can fill multiple batches with response bodies. Readers
    # on other nodes need the two list-view assets as soon as it seals.
    root = snapshot.output_dir
    for plugin in ("responses", "wget", "archivewebpage", "singlefile", "screenshot", "favicon"):
        directory = root / plugin
        directory.mkdir(parents=True, exist_ok=True)
        if plugin in ("screenshot", "favicon"):
            image = Path(__file__).parent / "fixtures/redirected-image/image.png"
            (directory / f"{plugin}.png").write_bytes(image.read_bytes())
        else:
            for i in range(65):
                (directory / str(i)).write_text(snapshot.url)
    paths = [name for name, _ in local_outputs(root, root) if "/" in name]
    assert set(paths[:2]) == {"favicon/favicon.png", "screenshot/screenshot.png"}
    assert {f"responses/{i}" for i in range(65)} <= set(paths)


@pytest.mark.parametrize("secondary_close_error", [False, True])
@pytest.mark.django_db(transaction=True)
def test_remote_directory_zip_aborts_response_without_completing_partial_archive(
    snapshot,
    settings,
    tmp_path,
    monkeypatch,
    secondary_close_error,
):
    import asyncio
    import io
    import os
    import time
    import zipfile
    from threading import Event

    from django.core.files.storage import FileSystemStorage

    from asgiref.typing import HTTPRequestEvent, HTTPScope
    from django.core.handlers.asgi import ASGIHandler
    from archivebox.core.routes_util import get_snapshot_host
    from django_streaming_zip import _StreamingQueueWriter
    from archivebox.storage.backends import UploadPending

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    output_dir = snapshot.output_dir / "output"
    prefix = output_dir.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote = bucket / prefix / "one.bin"
    remote.parent.mkdir(parents=True)
    first = os.urandom(256 * 1024)
    remote.write_bytes(first)
    File.objects.bulk_create(
        [
            File(snapshot=snapshot, path=(prefix / "one.bin").as_posix(), size=len(first)),
            File(snapshot=snapshot, path=(prefix / "two.bin").as_posix(), size=1),
        ],
    )
    assert snapshot.seal()

    first_body_sent = Event()
    open_file = getattr(FileSystemStorage, "_open")

    def open_remote(storage, name, mode="rb"):
        if Path(storage.location) == bucket and name.endswith("/two.bin"):
            assert first_body_sent.wait(timeout=5)
            # Ensure the initial coalescing deadline is already past when a
            # naive writer tries to emit the central directory on failure.
            time.sleep(0.07)
            raise UploadPending(name)
        return open_file(storage, name, mode)

    monkeypatch.setattr(FileSystemStorage, "_open", open_remote)
    close_errors = []
    if secondary_close_error:
        close_zip = zipfile.ZipFile.close

        def close_with_error(archive):
            serving_zip = isinstance(archive.fp, _StreamingQueueWriter)
            close_zip(archive)
            if serving_zip:
                close_errors.append(True)
                raise OSError("ZIP cleanup also failed")

        monkeypatch.setattr(zipfile.ZipFile, "close", close_with_error)
    host = get_snapshot_host(str(snapshot.id))
    messages = []

    async def run():
        received = False

        async def receive() -> HTTPRequestEvent:
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return await asyncio.Future()

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and message.get("body"):
                first_body_sent.set()

        scope: HTTPScope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/output/",
            "raw_path": b"/output/",
            "root_path": "",
            "server": None,
            "client": None,
            "extensions": None,
            "query_string": b"files=1&download=zip",
            "headers": [(b"host", host.encode())],
        }
        with pytest.raises(UploadPending):
            await asyncio.wait_for(ASGIHandler()(scope, receive, send), timeout=10)

    asyncio.run(run())
    assert len(close_errors) == int(secondary_close_error)
    assert messages[0]["status"] == 200
    chunks = messages[1:]
    assert chunks and all(chunk.get("more_body") for chunk in chunks)
    partial = b"".join(chunk["body"] for chunk in chunks)
    assert partial.startswith(b"PK\x03\x04") and len(partial) >= len(first)
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(partial))


def test_local_outputs_keep_nested_names_and_current_metadata(tmp_path):
    from archivebox.storage.workers import local_outputs
    from django_filesystem_migrations.storage import fingerprint

    root = tmp_path / "archive" / "capture"
    nested = root / "responses" / "café"
    nested.mkdir(parents=True)
    source = Path(__file__).parent / "fixtures/redirected-image/image.png"
    output = nested / "image.png"
    output.write_bytes(source.read_bytes())
    (nested / "link").symlink_to(output)
    (root / "alias").symlink_to(nested, target_is_directory=True)
    (nested / ".archivebox-temporary").write_bytes(source.read_bytes())
    for private in (".Persona", ".abx-dl"):
        (root / private).mkdir()
        (root / private / "image.png").write_bytes(source.read_bytes())

    # The cache checkpoint uses the archive-relative key and the complete
    # fingerprint. Incremental scans include the boundary itself.
    info = output.lstat()
    rows = list(local_outputs(root, tmp_path, since=info.st_ctime_ns))
    assert [(name, fingerprint(item)) for name, item in rows] == [("archive/capture/responses/café/image.png", fingerprint(info))]
    assert not list(local_outputs(root, tmp_path, since=info.st_ctime_ns + 1))

    # Creating a nested response leaves the parent timestamp untouched.
    # Revisit the child, skip reported files, then let the seal see late writes.
    directories = {}
    known = {"responses/café/image.png"}
    plugin = root / "responses"
    assert not list(local_outputs(plugin, root, known=known, directories=directories))
    (nested / "next.png").write_bytes(source.read_bytes())
    (nested / "worker.log").write_text("completed")
    new = list(local_outputs(plugin, root, known=known, directories=directories))
    assert [name for name, _ in new] == ["responses/café/next.png"]
    assert not list(local_outputs(plugin, root, known=known, directories=directories))
    output.write_bytes(source.read_bytes() * 2)
    assert dict(local_outputs(plugin, root))["responses/café/image.png"].st_size == source.stat().st_size * 2


def test_storage_pages_past_pending_plugin_retries(crawl):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone

    from archivebox.core.models import Snapshot
    from archivebox.storage.workers import sealed_captures

    pages = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://news.ycombinator.com/item?id={45700000 + i}",
                timestamp=str(1923400000 + i),
                status="sealed",
                retry_at=None,
            )
            for i in range(259)
        ],
    )
    ordered = sorted(pages, key=lambda page: page.pk)
    for page in ordered:
        page.output_dir.mkdir(parents=True, exist_ok=True)
    Snapshot.objects.filter(pk__in=[page.pk for page in ordered[3:]]).update(config={"RETRY_PLUGINS": ["title"]})
    Snapshot.objects.filter(pk=ordered[1].pk).update(config={"RETRY_PLUGINS": []})
    Snapshot.objects.filter(pk=ordered[2].pk).update(retry_at=timezone.now())

    # The first page contains only pending reruns. Pagination must advance
    # using the last row read even when the worker can publish none of them.
    expected = [ordered[1].pk, ordered[0].pk]
    assert list(Snapshot.settled().order_by("-pk").values_list("pk", flat=True)) == expected
    with CaptureQueriesContext(connection) as queries:
        assert [row.pk for row in sealed_captures(None, set()) if isinstance(row, Snapshot)] == expected
    # Applying the JSON lookup in WHERE causes a full scan and sort per
    # page on PostgreSQL even with an index on the pagination key.
    for query in queries:
        assert "RETRY_PLUGINS" not in query["sql"].partition(" WHERE ")[2]
    retry = {(Snapshot, page.pk) for page in ordered}
    assert [row.pk for row in sealed_captures(timezone.now(), retry) if isinstance(row, Snapshot)] == expected


@pytest.mark.django_db(transaction=True)
def test_scanner_queues_only_and_worker_rechecks_seal(snapshot, settings, tmp_path):
    from archivebox.machine.models import Process
    from archivebox.storage.workers import reconcile, scan_captures
    from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE
    from archivebox.workers.filesystem_background_jobs import job_queue

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    output = snapshot.output_dir / "title/title.txt"
    output.parent.mkdir(parents=True)
    output.write_text(snapshot.url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    remote = bucket / output.relative_to(CONSTANTS.ARCHIVE_DIR)
    ((job, _),) = scan_captures([snapshot], worker_type=UPLOAD_WORKER_TYPE)
    assert job.status == "queued"
    assert job.machine_id == Process.current().machine_id
    assert not remote.exists()
    assert not File.objects.filter(snapshot=snapshot).exists()
    assert job.cmd[1:] == [f"core.snapshot:{snapshot.pk}"]
    # Queuing a page and even opening a local cache do not imply an upload.
    assert not job_queue.rows()
    # A restart separates discovery from execution. A queued ID grants no
    # right to publish a directory a runner has since reopened for writing.
    snapshot.status = snapshot.StatusChoices.STARTED
    snapshot.save(update_fields=["status"])
    reconcile(storages["archive"], {})
    job.refresh_from_db()
    assert (job.status, job.exit_code) == ("exited", 0)
    assert not remote.exists()
    assert snapshot.seal()
    ((job, _),) = scan_captures([snapshot], worker_type=UPLOAD_WORKER_TYPE)
    from django.utils import timezone

    reconcile(storages["archive"], {}, since=timezone.now())
    job.refresh_from_db()
    assert (job.status, job.exit_code) == ("exited", 0)
    assert remote.read_bytes() == output.read_bytes()
    assert not job_queue.rows()

    # A full pass still inspects the published capture. A checkpoint hit
    # must contribute neither a completed capture nor a pending upload.
    counts = {"done": 0, "total": 0}
    verified = {}
    since = reconcile(storages["archive"], verified, progress=counts)
    assert counts == {"done": 0, "total": 0}
    # A seal notification can find late symlinks on an already checked
    # snapshot. Two new entries are one capture, even without a new body.
    for name in ("first", "second"):
        output.with_name(name).symlink_to(output.name)
    retry = {(type(snapshot), snapshot.pk)}
    reconcile(storages["archive"], verified, since=since, retry=retry, progress=counts)
    assert (counts["done"], counts["total"]) == (1, 1)
    for name in ("first", "second"):
        assert remote.with_name(name).read_bytes() == output.read_bytes()
    reconcile(storages["archive"], verified, progress=counts)
    assert (counts["done"], counts["total"]) == (1, 1)
    assert not job_queue.rows()


def test_periodic_upload_only_loads_local_captures(crawl):
    from uuid import UUID

    from archivebox.core.models import Snapshot
    from archivebox.storage.workers import sealed_captures

    pages = Snapshot.objects.bulk_create(
        [
            Snapshot(
                crawl=crawl,
                url=f"https://news.ycombinator.com/item?id={45700000 + i}",
                timestamp=str(1923400000 + i),
                status="sealed",
                retry_at=None,
            )
            for i in range(4)
        ],
    )
    local, legacy, dashed, peer = pages
    local.output_dir.mkdir(parents=True)
    (CONSTANTS.ARCHIVE_DIR / legacy.timestamp).mkdir()
    dashed.output_dir.with_name(str(UUID(str(dashed.pk)))).mkdir(parents=True)
    # An interrupted migration can leave more than one spelling on disk.
    (CONSTANTS.ARCHIVE_DIR / local.timestamp).mkdir()
    found = [row.pk for row in sealed_captures(None, set()) if isinstance(row, Snapshot)]
    assert peer.pk not in found
    # A seal notification is visible on every machine. A peer with no
    # local tree has nothing to verify, even when it sees the same DB row.
    from archivebox.storage.workers import scan_captures
    from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE
    from django.utils import timezone

    recent = sealed_captures(timezone.now(), {(Snapshot, peer.pk)}, models=(Snapshot,))
    assert not list(scan_captures(recent, worker_type=UPLOAD_WORKER_TYPE))
    assert sorted(found) == sorted(page.pk for page in (local, legacy, dashed))


@pytest.mark.parametrize("kind", ["crawl", "snapshot"])
def test_index_conflict_does_not_repeat_on_each_snapshot_seal(kind, request, settings, tmp_path, caplog):
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.workers import checkpoint_path, prepare_rerun, read_checkpoint, reconcile

    capture = request.getfixturevalue(kind)
    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = archive_storage()
    if kind == "crawl":
        # A failed upload drops its checkpoint entry but keeps the Crawl's
        # rerun marker. The next pass must still replace the old index.
        prepare_rerun(capture)
    assert capture.seal()
    local = capture.output_dir / "index.jsonl"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(json.dumps({"id": str(capture.pk), "status": "started"}))
    remote = bucket / local.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote.parent.mkdir(parents=True)
    published = json.dumps({"id": str(capture.pk), "status": "sealed"})
    remote.with_suffix(".saved").write_text(published)
    remote.symlink_to(remote.with_suffix(".saved").name)
    checkpoint = checkpoint_path(storage, capture)
    verified, retry = {}, set()
    since = reconcile(storage, verified, retry=retry)
    assert "FileExistsError" in caplog.text
    assert "index.jsonl" not in read_checkpoint(checkpoint)
    assert remote.read_text() == published and local.read_text() != published

    caplog.clear()
    reconcile(storage, verified, since=since, retry=retry)
    assert "Upload failed" not in caplog.text
    assert (storage.remote, type(capture), capture.pk) not in verified
    assert "index.jsonl" not in read_checkpoint(checkpoint)
    assert remote.read_text() == published and local.read_text() != published

    # A full pass must still reconcile a repaired copy without a new seal.
    remote.unlink()
    remote.with_suffix(".saved").rename(remote)
    changed = published + "\n"
    local.write_text(changed)
    reconcile(storage, verified, retry=retry)
    assert read_checkpoint(checkpoint)["index.jsonl"][-1] == hashlib.sha256(changed.encode()).hexdigest()
    assert remote.read_text() == changed
    assert not checkpoint.with_suffix(".rerun").exists()


def test_published_manifest_replaces_only_the_index(snapshot, settings, tmp_path, caplog):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.storage.workers import checkpoint_path, read_checkpoint, reconcile, upload_capture

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    storage = storages["archive"]
    output = snapshot.output_dir / "title/title.txt"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("Published")
    ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", output_files={"title.txt": {"size": 9}})
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    reconcile(storage, {})
    local = snapshot.output_dir / "index.jsonl"
    name = local.relative_to(CONSTANTS.ARCHIVE_DIR)
    published = (bucket / name).read_bytes()
    checkpoint = checkpoint_path(storage, snapshot)
    assert read_checkpoint(checkpoint)["title/title.txt"][-1] == hashlib.sha256(output.read_bytes()).hexdigest()

    # A layout migration used to regenerate the local manifest after publication.
    changed = published + b"\n"
    local.write_bytes(changed)
    with CaptureQueriesContext(connection) as queries:
        reconcile(storage, {})
    assert "Upload failed" not in caplog.text
    from archivebox.machine.models import Process
    from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE

    assert Process.objects.filter(worker_type=UPLOAD_WORKER_TYPE, status="exited", exit_code=0).exists()
    assert read_checkpoint(checkpoint)["index.jsonl"][-1] == hashlib.sha256(changed).hexdigest()
    assert local.read_bytes() == changed == (bucket / name).read_bytes()
    assert File.objects.get(snapshot=snapshot, path=str(name)).size == len(changed)
    assert not any('"core_archiveresult"."output_files"' in query["sql"] for query in queries)
    assert upload_capture(snapshot, storage)
    local.write_bytes(published)
    reconcile(storage, {})
    assert (bucket / name).read_bytes() == published
    assert read_checkpoint(checkpoint)["index.jsonl"][-1] == hashlib.sha256(published).hexdigest()


@pytest.mark.django_db(transaction=True)
def test_restart_publishes_interrupted_snapshots_before_rechecking_completed_ones(crawl, settings, tmp_path):
    from archivebox.core.models import Snapshot
    from archivebox.storage.workers import reconcile, sealed_captures, upload_capture

    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": tmp_path / "bucket"}},
    }
    storage = storages["archive"]
    pages = []
    for i in range(5):
        snap = Snapshot.objects.create(
            crawl=crawl,
            url=f"https://news.ycombinator.com/item?id={45700000 + i}",
            timestamp=str(1923400000 + i),
        )
        root = snap.output_dir
        # A restart can precede even the first upload of a sealed capture.
        image = root / ("staticfile/image.png" if i == 0 else "screenshot/screenshot.png")
        image.parent.mkdir(parents=True)
        image.write_bytes((Path(__file__).parent / "fixtures/redirected-image/image.png").read_bytes())
        snap.write_index_jsonl()
        assert snap.seal()
        pages.append(snap)
        if i == 1:
            # A large crawl can fill an entire page of newer local directories
            # before the oldest snapshot finishes uploading. Even unsealed
            # directories count towards the discovery batch size.
            newer = Snapshot.objects.bulk_create(
                [
                    Snapshot(crawl=crawl, url=f"https://news.ycombinator.com/item?id={45701000 + j}", timestamp=str(1923401000 + j))
                    for j in range(256)
                ],
            )
            for pending in newer:
                pending.output_dir.mkdir(parents=True)
    static, interrupted, later, untouched, complete = pages
    assert not File.objects.filter(snapshot=static).exists()
    # A real destination conflict interrupts publication after the
    # screenshot but before the manifest. Clearing the conflict lets the
    # ordinary restart path finish both captures from their checkpoints.
    for partial in (later, interrupted):
        local = partial.output_dir / "title/title.txt"
        local.parent.mkdir()
        local.write_text(partial.url)
        remote = tmp_path / "bucket" / local.relative_to(CONSTANTS.ARCHIVE_DIR)
        remote.parent.mkdir(parents=True)
        remote.with_suffix(".saved").write_text(complete.url)
        remote.symlink_to(remote.with_suffix(".saved").name)
        with pytest.raises(FileExistsError):
            upload_capture(partial, storage)
        remote.unlink()
    assert upload_capture(complete, storage)
    # An earlier admission can finish last, just before the server restarts.
    # An uploaded screenshot cannot stand in for the final root manifest.
    assert File.objects.filter(snapshot=interrupted, path__endswith="/screenshot.png").exists()
    assert not File.objects.filter(snapshot=interrupted, path__endswith="/index.jsonl").exists()
    order = [s.pk for s in sealed_captures(None, set()) if isinstance(s, Snapshot)]
    assert order.index(interrupted.pk) < order.index(complete.pk)

    # Repeated restarts must not strand the oldest interrupted upload behind
    # newer seals, even when no files have been published yet.
    assert order.index(static.pk) < order.index(interrupted.pk)
    assert order.index(interrupted.pk) < order.index(later.pk) < order.index(untouched.pk)
    from archivebox.storage.workers import queued_captures, scan_captures
    from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE

    # Discovery and execution read different model instances. The worker
    # must preserve the interrupted uploads' priority across that boundary.
    jobs = scan_captures(sealed_captures(None, set()), worker_type=UPLOAD_WORKER_TYPE)
    resumed = {row.pk for _, row, resuming in queued_captures(jobs, worker_type=UPLOAD_WORKER_TYPE) if resuming}
    assert resumed == {static.pk, interrupted.pk, later.pk, untouched.pk}
    reconcile(storage, {})
    for snap in pages:
        index = snap.output_dir / "index.jsonl"
        assert (tmp_path / "bucket" / index.relative_to(CONSTANTS.ARCHIVE_DIR)).read_bytes() == index.read_bytes()
        assert File.objects.filter(snapshot=snap, path__endswith="/index.jsonl").count() == 1
