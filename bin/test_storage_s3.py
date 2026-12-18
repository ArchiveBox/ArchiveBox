"""Test an existing S3 test bucket using AWS_ENDPOINT_URL_S3 and AWS credentials."""

import hashlib
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4


def main(root: Path, bucket: str):
    os.chdir(root)
    from archivebox.config.django import setup_django

    setup_django()
    from archivebox.storage.check import measure
    from archivebox.storage.s3 import ArchiveS3Storage

    # Scope all writes, including the transfer check, to one disposable prefix.
    options = {
        "bucket_name": bucket,
        "endpoint_url": os.environ["AWS_ENDPOINT_URL_S3"],
        "region_name": os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        "location": f"test-{uuid4().hex}",
    }
    remote = ArchiveS3Storage(**options)
    prefix = "1700000000/wget"
    data = (Path(__file__).resolve().parents[1] / "archivebox/tests/fixtures/responsive-images/google-drive.wacz").read_bytes()
    objects = []
    try:
        for filename, content in (("capture.wacz", data), ("alias.wacz" + remote.link_suffix, b"capture.wacz")):
            obj = remote.bucket.Object(f"{remote.location}/{prefix}/{filename}")
            response = obj.put(Body=content)
            objects.append((obj, response.get("VersionId")))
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
