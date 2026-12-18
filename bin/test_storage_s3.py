"""Run with `uv run python bin/test_storage_s3.py` and rclone on PATH."""

import hashlib
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

from botocore.config import Config


def main(root: Path):
    # Keep both Django's collection and the S3 server inside this test run.
    os.chdir(root)
    from archivebox.config.django import setup_django

    setup_django()
    from archivebox.storage.check import measure
    from archivebox.storage.s3 import ArchiveS3Storage

    bucket = root / "store" / "archivebox"
    prefix = "1700000000/wget"
    output = bucket / prefix
    output.mkdir(parents=True)
    data = (Path(__file__).resolve().parents[1] / "archivebox/tests/fixtures/responsive-images/google-drive.wacz").read_bytes()
    (output / "capture.wacz").write_bytes(data)
    (output / "alias.wacz.rclonelink").write_text("capture.wacz")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    access, secret = secrets.token_hex(12), secrets.token_hex(24)
    address = f"{host}:{port}"
    server = subprocess.Popen(
        ["rclone", "--config", os.devnull, "serve", "s3", str(bucket.parent), "--addr", address, "--auth-key", f"{access},{secret}"],
    )
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                socket.create_connection((host, port), timeout=0.2).close()
                break
            except OSError:
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        options = {
            "bucket_name": bucket.name,
            "endpoint_url": f"http://{address}",
            "region_name": "us-east-1",
            "access_key": access,
            "secret_key": secret,
        }
        remote = ArchiveS3Storage(**options, client_config=Config(request_checksum_calculation="when_required"))
        result = measure({"provider": "s3", "options": options})
        assert "error" not in result, result
        for metric in ("list_ms", "upload_bytes_per_second", "download_bytes_per_second"):
            value = result[metric]
            assert isinstance(value, (int, float)) and value > 0, (metric, value)
        assert not list(bucket.rglob("transfer.bin"))
        digest = hashlib.sha256(data).digest()
        assert remote.sha256(f"{prefix}/capture.wacz") == digest
        assert remote.sha256(f"{prefix}/alias.wacz") == digest
        try:
            remote.sha256(f"{prefix}/missing.wacz")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("Hashed a missing key")
    finally:
        server.terminate()
        server.wait(timeout=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory))
