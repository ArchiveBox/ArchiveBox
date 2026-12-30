"""Stream remote object bodies through the collection's transfer limits."""

import io
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from urllib.parse import urlsplit

from django.conf import settings


def storage_domain():
    """Use the configured service hostname, never a bucket, path or credential."""
    from .connection import BACKENDS

    remote = settings.STORAGES.get("archive_remote", {})
    options = remote.get("OPTIONS", {})
    backend = remote.get("BACKEND")
    if backend == BACKENDS["s3"][1]:
        region = options.get("region_name")
        default = f"s3.{region}.amazonaws.com" if region else "s3.amazonaws.com"
        return (urlsplit(options.get("endpoint_url") or "").hostname or default).rstrip(".")
    if backend == BACKENDS["ftp"][1]:
        # FTP credentials may contain URL delimiters. Parse only the host.
        return (urlsplit("//" + options["location"].rsplit("@", 1)[-1]).hostname or "").rstrip(".")
    if backend == BACKENDS["sftp"][1]:
        return options["host"].lower().rstrip(".")
    if backend == BACKENDS["azure"][1]:
        return f"{options['account_name']}.blob.core.windows.net".lower()
    if backend == BACKENDS["gcloud"][1]:
        return "storage.googleapis.com"
    if backend == BACKENDS["dropbox"][1]:
        return "content.dropboxapi.com"
    return ""


_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="storage-limits")


# The single reader shares one config lookup across concurrent SDK threads.
# Expire it during long uploads so a saved edit takes effect without a restart.
def _load_limits():
    from django.db import connections
    from archivebox.plugins.discovery import plugin_modules
    from archivebox.plugins.host import host

    try:
        domain = storage_domain()
        if domain:
            for module in plugin_modules("limits").values():
                if get_limits := getattr(module, "get_transfer_limits", None):
                    if limits := get_limits(host.request_config(), domain):
                        return limits
    finally:
        connections.close_all()


@lru_cache(maxsize=1)
def _current_limits(second):
    return _reader.submit(_load_limits)


def transfer_limits():
    if not settings.DATABASES:
        return None
    return _current_limits(int(time.monotonic())).result()


class TransferStream:
    def __init__(self, stream, direction):
        self.source = io.BytesIO(stream) if isinstance(stream, (bytes, bytearray)) else stream
        self.direction = direction

    def __getattr__(self, name):
        return getattr(self.source, name)

    def read(self, size=None, **kwargs):
        # A storage client may ask for an entire object. Keep its read-all
        # semantics while metering small reads even on a single large transfer.
        if size is None or size < 0:
            return b"".join(iter(lambda: self.read(65536, **kwargs), b""))
        limits = transfer_limits()
        if limits:
            size = min(size, limits.chunk_size(self.direction))
        data = self.source.read(size, **kwargs)
        if limits and data:
            limits.record(self.direction, len(data))
        return data

    def stream(self, amt, **kwargs):
        # requests.iter_content consumes urllib3's stream() directly.
        while chunk := self.read(amt or 65536, **kwargs):
            yield chunk

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def before_upload(request, **kwargs):
    # Signatures and checksums read the source before sending it. Only meter
    # the prepared body, including each retry, and never wrap it twice.
    if request.body is not None and not isinstance(request.body, TransferStream):
        request.body = TransferStream(request.body, "upload")


def after_download(parsed, **kwargs):
    if body := parsed.get("Body"):
        # Retain botocore's content length and checksum verification around
        # the raw reads for both managed downloads and direct GetObject calls.
        body._raw_stream = TransferStream(body._raw_stream, "download")


class StorageAdapter:
    """Keep the provider's TLS and retry policy on its own requests session."""

    def __init__(self, session):
        self.adapter = session.get_adapter("https://")
        session.mount("https://", self)

    def close(self):
        self.adapter.close()

    def send(self, request, **kwargs):
        # Metadata, OAuth and listings share these sessions with file bodies.
        # Only meter object requests, including ranged GETs and multipart PUTs.
        url = urlsplit(request.url)
        upload = download = False
        if url.hostname == "content.dropboxapi.com":
            upload = "/files/upload" in url.path
            download = url.path.endswith("/files/download")
        elif url.hostname == "storage.googleapis.com":
            upload = "/upload/" in url.path and request.method in ("PUT", "POST")
            download = "alt=media" in url.query
        elif url.hostname and url.hostname.endswith(".blob.core.windows.net"):
            upload = request.method == "PUT" and "comp=blocklist" not in url.query
            download = request.method == "GET" and "comp=" not in url.query
        if upload and request.body:
            before_upload(request)
        response = self.adapter.send(request, **kwargs)
        if download and response.ok:
            response.raw = TransferStream(response.raw, "download")
        return response


class FTPConnection:
    def __init__(self, connection):
        self.connection = connection

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def storbinary(self, cmd, fp, blocksize):
        return self.connection.storbinary(cmd, TransferStream(fp, "upload"), blocksize)

    def retrbinary(self, cmd, callback):
        def receive(data):
            if limits := transfer_limits():
                limits.record("download", len(data))
            callback(data)

        limits = transfer_limits()
        size = limits.chunk_size("download") if limits else 65536
        return self.connection.retrbinary(cmd, receive, size)
