"""Test an existing S3 test bucket using AWS_ENDPOINT_URL_S3 and AWS credentials."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4


def main(root: Path, bucket: str):
    os.chdir(root)
    # Keep init isolated even if the caller normally uses an external DB.
    os.environ.update(DATA_DIR=str(root), ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_DATABASE_NAME=str(root / "index.sqlite3"))

    # The admin tests draft credentials in a fresh process without a collection.
    # Calling measure() only after setup_django() misses dependencies on the DB.
    options = {
        "bucket_name": bucket,
        "endpoint_url": os.environ["AWS_ENDPOINT_URL_S3"],
        "region_name": os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        "location": f"test-{uuid4().hex}",
    }
    check = subprocess.run(
        [sys.executable, "-m", "archivebox.storage.check"],
        input=json.dumps({"provider": "s3", "options": options}),
        text=True,
        capture_output=True,
        check=True,
    )
    result = json.loads(check.stdout)
    assert "error" not in result, result
    assert all(result[key] > 0 for key in ("list_ms", "upload_bytes_per_second", "download_bytes_per_second")), result
    assert not (root / "index.sqlite3").exists()

    # Real collection uploads check the migration state before publishing.
    subprocess.run([sys.executable, "-m", "archivebox", "init"], check=True)
    from archivebox.config.django import setup_django

    setup_django()
    from django.conf import settings
    from django.core.files import File
    from django.test import override_settings
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.check import measure
    from archivebox.storage.s3 import ArchiveS3Storage

    # Scope all writes, including the transfer check, to one disposable prefix.
    remote = ArchiveS3Storage(**options)
    prefix = "1700000000/wget"
    data = (Path(__file__).resolve().parents[1] / "archivebox/tests/fixtures/responsive-images/google-drive.wacz").read_bytes()
    objects = []
    try:
        for filename, content in (("capture.wacz", data), ("alias.wacz" + remote.link_suffix, b"capture.wacz")):
            obj = remote.bucket.Object(f"{remote.location}/{prefix}/{filename}")
            response = obj.put(Body=content)
            objects.append((obj, response.get("VersionId")))
        if remote._b2:
            # A deep wget path must be retrievable from the logical filename
            # and discoverable by a cold node with only the snapshot prefix.
            name = f"{prefix}/" + "repeated/β/" * 112 + "archive.zip"
            source = root / "archive.zip"
            source.write_bytes(data)
            with source.open("rb") as stream:
                assert remote.save(name, File(stream, name=name)) == name
            obj = remote.bucket.Object(remote._normalize_name(name))
            objects.append((obj, obj.version_id))
            assert len(obj.key.encode()) <= 1024
            assert obj.content_type == "application/zip"
            assert name in remote.existing_outputs("1700000000/")
            assert remote.sha256(name) == hashlib.sha256(data).digest()
            with remote.open_range(name, 10, 30) as body:
                assert body.read() == data[10:30]
        # A concurrent replacement can change Django's path-based File.size
        # after the upload worker has already opened and hashed the old inode.
        # Keep this multipart fixture distinct from the storage check's transfer.bin.
        source = root / "multipart.bin"
        payload = os.urandom(remote.transfer_config.multipart_threshold + 1)
        source.write_bytes(payload)
        name = f"{prefix}/{source.name}"
        obj = remote.bucket.Object(remote._normalize_name(name))
        completed = []

        def remember_upload(parsed, **kwargs):
            completed.append(parsed.get("VersionId"))

        remote.transfer_client.meta.events.register("after-call.s3.CompleteMultipartUpload", remember_upload)
        with source.open("rb") as stream:
            source.rename(root / "original.bin")
            source.write_bytes(b"replacement")
            saved = remote.save(name, File(stream, name=name))
            objects.append((obj, completed[0] if completed else obj.version_id))
            assert saved == name and not stream.closed
            assert remote.sha256(name) == hashlib.sha256(payload).digest()
            if Path("/proc/self/fd").is_dir():
                assert len(completed) == 1
        backend = {"BACKEND": "archivebox.storage.s3.ArchiveS3Storage", "OPTIONS": options}
        with override_settings(STORAGES={**settings.STORAGES, "archive_remote": backend}):
            storage = archive_storage()
            calls = []

            def record_call(model, **kwargs):
                calls.append(model.name)

            # Observe both real boto3 clients so a metadata request on the
            # Django client cannot escape the single-GET assertion.
            for client in (storage.remote.connection.meta.client, storage.remote.transfer_client):
                client.meta.events.register("before-call.s3", record_call)
            restored = storage.restore(name, recorded=False)
            assert restored.read_bytes() == payload
            assert calls == ["GetObject"], calls
            assert storage.restore(f"{prefix}/alias.wacz", recorded=False).read_bytes() == data

            from archivebox.storage.workers import fingerprint, upload_file

            # LIST already proves a size mismatch. A same-size edit must
            # fetch the remote bytes once, then reuse the rejected version.
            calls.clear()
            changed = bytes([payload[0] ^ 1]) + payload[1:]
            for edit, expected_gets in ((b"replacement", 0), (changed, 1), (None, 1)):
                if edit is not None:
                    restored.write_bytes(edit)
                listing = storage.remote.existing_outputs(prefix)
                try:
                    upload_file(storage, name, fingerprint(restored.stat()), listing)
                except FileExistsError:
                    pass
                else:
                    raise AssertionError("Accepted conflicting bytes")
                assert calls.count("GetObject") == expected_gets, calls
            restored.write_bytes(payload)
            assert upload_file(storage, name, fingerprint(restored.stat()), listing) == hashlib.sha256(payload).hexdigest()
            assert calls.count("GetObject") == 2, calls
        result = measure({"provider": "s3", "options": options})
        assert "error" not in result, result
        for metric in ("list_ms", "upload_bytes_per_second", "download_bytes_per_second"):
            value = result[metric]
            assert isinstance(value, (int, float)) and value > 0, (metric, value)
        assert not any(obj.key.endswith("/transfer.bin") for obj in remote.bucket.objects.filter(Prefix=f"{remote.location}/"))
        digest = hashlib.sha256(data).digest()
        assert remote.sha256(f"{prefix}/capture.wacz") == digest
        assert remote.sha256(f"{prefix}/alias.wacz") == digest
        assert f"{prefix}/alias.wacz" in remote.existing_outputs(prefix)
        try:
            remote.sha256(f"{prefix}/missing.wacz")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("Hashed a missing key")
    finally:
        # Delete the exact version we wrote so versioned stores retain no test data.
        for obj, version in objects:
            obj.delete(**({"VersionId": version} if version else {}))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: uv run python bin/test_storage_s3.py TEST_BUCKET")
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory), sys.argv[1])
