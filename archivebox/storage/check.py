"""Measure the draft storage connection without loading a collection."""

import hashlib
import json
import os
import signal
import socket
import sys
from contextlib import suppress
from time import perf_counter
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import storages

from .connection import ArchiveFTPStorage, remote_config

if TYPE_CHECKING:
    from storages.backends.apache_libcloud import LibCloudStorage
    from storages.backends.sftpstorage import SFTPStorage
    from .s3 import ArchiveS3Storage

SIZE = 25_000_000


def failure(stage, exc):
    # Provider errors can contain credentials, signing headers or complete
    # request URLs. Only return fixed messages to the browser.
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    if type(exc).__name__ == "ParamValidationError" and "Invalid bucket name" in str(exc):
        return {"error": "Invalid bucket name.", "field": "bucket_name"}
    if code == "NoSuchBucket":
        return {"error": "Bucket not found.", "field": "bucket_name"}
    if code in {"InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidToken"}:
        return {"error": "Authentication failed.", "field": "access_key" if code == "InvalidAccessKeyId" else "secret_key"}
    if code in {"PermanentRedirect", "AuthorizationHeaderMalformed", "IncorrectEndpoint"}:
        return {"error": "Check the endpoint and region.", "field": "region_name"}
    if type(exc).__name__ in {"AuthenticationException", "ClientAuthenticationError", "RefreshError", "AuthError", "InvalidCredsError"}:
        return {"error": "Authentication failed."}
    if code in {"AccessDenied", "403"} or isinstance(exc, PermissionError):
        return {"error": f"{stage} denied."}
    if isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__:
        return {"error": f"{stage} timed out."}
    if type(exc).__name__ in {"EndpointConnectionError", "ConnectionError", "SSLError"}:
        return {"error": "Endpoint unreachable.", "field": "endpoint_url"}
    return {"error": f"{stage} failed."}


def measure(data):
    stage = "Connection"
    try:
        storage = storages.create_storage(remote_config(data))
        # A unique directory scopes the listing to one object even in a
        # multi-terabyte collection. Generate incompressible bytes off the clock.
        directory = f"archivebox-check-{uuid4().hex}"
        filename = "transfer.bin"
        name = f"{directory}/{filename}"
        payload = os.urandom(SIZE)
        expected = hashlib.sha256(payload).digest()
        content = ContentFile(payload, name=filename)
        version = None
        # remote_config maps each provider to a fixed backend. Keep the
        # optional SDKs out of connections that don't use them.
        s3 = cast("ArchiveS3Storage", storage) if data["provider"] == "s3" else None
        if s3 is not None:
            # On versioned buckets a plain DELETE only hides the probe. Capture
            # the upload response on this disposable client without a HEAD.
            def remember_version(parsed, **kwargs):
                nonlocal version
                version = parsed.get("VersionId")

            events = s3.bucket.meta.client.meta.events
            for operation in ("PutObject", "CompleteMultipartUpload"):
                events.register(f"after-call.s3.{operation}", remember_version)
        stage = "Upload"
        start = perf_counter()
        try:
            saved = storage.save(name, content)
        except Exception as exc:
            # A timeout can hide a successful write. Try the unique key once,
            # without turning a rejected login into a second connection attempt.
            if isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__:
                with suppress(Exception):
                    storage.delete(name)
            raise
        uploaded = perf_counter()
        try:
            if saved != name:
                return {"error": "Storage changed the file name."}
            stage = "Directory listing"
            if s3 is not None:
                found = any(key == name for key, _ in s3.iter_objects(directory + "/"))
            elif data["provider"] == "libcloud":
                # LibCloudStorage.listdir fetches the whole container first.
                libcloud = cast("LibCloudStorage", storage)
                container = libcloud.driver.get_container(libcloud.bucket)
                objects = libcloud.driver.iterate_container_objects(container, prefix=directory + "/")
                found = any(obj.name == name for obj in objects)
            else:
                _, files = storage.listdir(directory)
                # Azure returns full blob names, most drivers return basenames.
                found = any(path.rsplit("/", 1)[-1] == filename for path in files)
            listed = perf_counter()
            if not found:
                return {"error": "File missing from directory listing."}
            stage = "Download"
            if s3 is not None:
                actual = s3.sha256(name)
            else:
                digest = hashlib.sha256()
                with storage.open(name, "rb") as remote:
                    while chunk := remote.read(1024 * 1024):
                        digest.update(chunk)
                actual = digest.digest()
            downloaded = perf_counter()
            if actual != expected:
                return {"error": "Downloaded file differs."}
        finally:
            # A failed read or listing still owns the just-created object.
            try:
                if version and s3 is not None:
                    s3.bucket.Object(s3._normalize_name(saved)).delete(VersionId=version)
                else:
                    storage.delete(saved)
                if isinstance(storage, ArchiveFTPStorage) and storage._connection is not None:
                    storage._connection.rmd(directory)
                elif data["provider"] == "sftp":
                    sftp = cast("SFTPStorage", storage)
                    client = sftp.sftp
                    if client is not None:
                        client.rmdir(sftp._remote_path(directory))
                elif data["provider"] == "dropbox":
                    storage.delete(directory)
            except Exception:
                stage = "Test file cleanup"
                raise
        return {
            "list_ms": round((listed - uploaded) * 1000, 1),
            "upload_bytes_per_second": round(SIZE / (uploaded - start)),
            "download_bytes_per_second": round(SIZE / (downloaded - listed)),
        }
    except Exception as exc:
        return failure(stage, exc)


if __name__ == "__main__":
    # Leave time for deletion if a provider stalls during listing or reading.
    def timeout(*args):
        raise TimeoutError

    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, timeout)
        signal.alarm(100)
    data = json.load(sys.stdin)
    socket.setdefaulttimeout(15)
    settings.configure(LIBCLOUD_PROVIDERS=data.get("providers", {}))
    print(json.dumps(measure(data)))
