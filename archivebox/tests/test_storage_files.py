"""Archive names are relative to the existing archive mount on every backend."""

import json
from pathlib import Path

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import storages

from archivebox.config.constants import CONSTANTS
from archivebox.core.models import ArchiveResult
from archivebox.storage.models import File

pytestmark = pytest.mark.django_db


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


@pytest.mark.parametrize("version", ["0.7.0", "0.9.5"])
@pytest.mark.django_db(transaction=True)
def test_backfill_preserves_files_and_is_restartable(snapshot, version):
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    snapshot.fs_version = version
    snapshot.save(update_fields=["fs_version"])
    root = snapshot.output_dir
    (root / "hashes").mkdir(parents=True, exist_ok=True)
    (root / "wget").mkdir(exist_ok=True)
    (root / "wget/unlisted").write_bytes(b"no tree walk")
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

    def migrate():
        MigrationExecutor(connection).migrate([("storage", "0001_initial")])
        MigrationExecutor(connection).migrate([("storage", "0002_register_snapshot_files")])
        return {Path(row.path.path).relative_to(root).as_posix(): row for row in File.objects.filter(snapshot=snapshot)}

    files = migrate()
    assert files.keys() == {"index.json", "wget/page.html", "wget/body.css", "title.txt", "assets/image.png", "title/legacy.txt"}
    assert files["wget/page.html"].archiveresult_id == result.id
    assert files["wget/page.html"].size == 13
    assert files["wget/body.css"].size == 15
    assert files["assets/image.png"].mimetype == "image/png"
    assert files["assets/image.png"].archiveresult_id is None
    assert files["index.json"].size == 2
    assert files == migrate()
    assert (root / "alias").is_symlink()
    assert (root / "wget/unlisted").read_bytes() == b"no tree walk"
    assert not (root / "assets").exists()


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
    type(snapshot).objects.filter(pk=snapshot.pk).update(status="sealed")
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
    with pytest.raises(FileExistsError):
        upload("snapshot", snapshot.pk)
    assert remote.read_bytes() == b"title"
    path.unlink()
    assert storage.exists(name) and storage.size(name) == 5
    assert "title.txt" in storage.listdir(str(Path(name).parent))[1]
    with File.objects.get(pk=entry.pk).path.open("rb") as stream:
        assert stream.read() == b"title"
    assert not path.exists()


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
