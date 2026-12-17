from pathlib import Path

import pytest
from django.core.files.storage import storages

from archivebox.config.constants import CONSTANTS
from archivebox.storage.models import File


@pytest.fixture
def bucket(settings, tmp_path):
    root = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": root}},
    }
    return root


@pytest.mark.django_db
def test_storage_update(snapshot, bucket):
    from archivebox.storage.maintenance import update_storage

    assert snapshot.seal()
    root = snapshot.output_dir
    prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR)
    remote = bucket / prefix / "wget"
    remote.mkdir(parents=True)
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
def test_storage_requires_explicit_backend(initialized_archive):
    from archivebox.tests.conftest import cli_env, run_archivebox_cmd

    env = cli_env(ARCHIVE_S3_BUCKET_NAME="")
    result = run_archivebox_cmd(["update", "--storage", "rescan", "--limit", "1"], env=env, cwd=initialized_archive)
    assert result.returncode != 0
    assert isinstance(result.stderr, str) and "ARCHIVE_S3_BUCKET_NAME" in result.stderr
    result = run_archivebox_cmd(["update", "--storage", "upload", "--rescan"], env=env, cwd=initialized_archive)
    assert result.returncode != 0
    assert isinstance(result.stderr, str) and "Run --storage separately" in result.stderr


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
    for _ in range(2):
        update_storage(selected, "migrate", batch_size=1)
        snapshot.refresh_from_db()
        assert not snapshot.fs_migration_needed
        assert (snapshot.output_dir / "title/title.txt").read_text() == snapshot.url
        assert (bucket / current / "title/title.txt").read_bytes() == remote.read_bytes()
        assert File.objects.filter(snapshot=snapshot, path=str(current / "title/title.txt")).count() == 1
