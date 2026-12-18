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
def test_rescan_commits_large_inventories_in_batches(snapshot, bucket):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.storage.maintenance import rescan_snapshot

    assert snapshot.seal()
    remote = bucket / snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR) / "references"
    remote.mkdir(parents=True)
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
        assert rows.count() == rows.filter(size=source.stat().st_size).count() == 1001
        prefix = remote.relative_to(bucket).as_posix()
        assert dict(archive_storage().children(prefix)) == {f"{n}.txt": source.stat().st_size for n in range(1001)}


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
    # Historical catalogs can contain two rows for a single object.
    key = str(prefix / "wget/index.html")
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


@pytest.mark.django_db(transaction=True)
def test_storage_setup(admin_client, settings):
    from django.test import Client
    from archivebox.machine.models import Machine
    from archivebox.storage.connection import BACKENDS, TOKEN, storage_settings
    from archivebox.storage.s3 import ArchiveS3Storage
    from archivebox.tests.conftest import ADMIN_TEST_HOST

    url = "/admin/storage/setup/"
    assert Client().get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    for provider in BACKENDS:
        assert admin_client.get(f"{url}configure/?provider={provider}", HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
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
    machine = Machine.current()
    machine.refresh_from_db()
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
