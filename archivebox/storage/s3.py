"""S3 object keys and symbolic links in existing archives."""

import hashlib
import posixpath
from collections import OrderedDict
from contextlib import closing
from functools import cached_property
from pathlib import PurePosixPath
from threading import Lock
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from botocore.config import Config
from botocore.exceptions import ClientError
from django.core.exceptions import SuspiciousFileOperation
from storages.backends.s3 import S3Storage

from archivebox.config.constants import CONSTANTS
from .backends import valid_name


def linked_snapshot(root, target):
    # A historical bookmark date may alias the original capture date. Never
    # let an object turn a public URL into a read of another owner or snapshot.
    path = posixpath.normpath(posixpath.join(posixpath.dirname(root), target))
    src, dst = PurePosixPath(root), PurePosixPath(path)
    try:
        same_snapshot = UUID(src.name) == UUID(dst.name)
    except ValueError:
        same_snapshot = False
    if (
        not valid_name(path)
        or len(src.parts) != 6
        or len(dst.parts) != 6
        or src.parts[:3] != dst.parts[:3]
        or src.parent.name != dst.parent.name
        or not same_snapshot
    ):
        raise SuspiciousFileOperation(root)
    return path


class ArchiveS3Storage(S3Storage):
    # django-storages sets these attributes dynamically from backend options.
    bucket_name: str
    location: str
    region_name: str | None
    endpoint_url: str | None
    secret_key: str | None
    # Older buckets represent symbolic links as objects containing relative
    # paths. Recognize them both on read and before claiming an upload key.
    link_suffix = ".rclonelink"
    _roots_lock = Lock()

    def __init__(self, *, if_none_match: bool | None = None, **options):
        options.setdefault("file_overwrite", True)
        options.setdefault("max_memory_size", 8 * 1024 * 1024)
        options.setdefault(
            "client_config",
            Config(
                s3={"addressing_style": options.get("addressing_style", "auto")},
                connect_timeout=3,
                read_timeout=20,
                retries={"total_max_attempts": 2},
                request_checksum_calculation="when_required",
            ),
        )
        super().__init__(**options)

        # B2 rejects conditional creates with 501. Branded endpoints have
        # no provider suffix, so an explicit setting wins over detection.
        # Never downgrade a failed conditional write and retry it unconditionally.
        if if_none_match is None:
            host = (urlsplit(self.endpoint_url or "").hostname or "").rstrip(".")
            parts = host.split(".")
            if_none_match = not (len(parts) == 4 and parts[0] == "s3" and parts[1] and parts[2:] == ["backblazeb2", "com"])
        self.if_none_match = if_none_match

    def _create_session(self):
        session = super()._create_session()
        if not self.if_none_match:
            return session

        # The managed transfer API rejects IfNoneMatch in ExtraArgs. Apply
        # the condition before signing, only to operations publishing a key.
        for operation in ("PutObject", "CompleteMultipartUpload"):
            session.events.register(f"before-parameter-build.s3.{operation}", self._create_only)
        return session

    @staticmethod
    def _create_only(params, **kwargs):
        params["IfNoneMatch"] = "*"

    def _save(self, name, content):
        try:
            return super()._save(name, content)
        except ClientError as exc:
            # Another writer may have won since the prefix listing. Let the
            # worker compare that object, never retry an unconditional write.
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] == 412:
                raise FileExistsError(name) from exc
            raise

    def existing_outputs(self, prefix, *, new=False):
        if new:
            # A new UUID has no historical alias. Seed the root before
            # starting the transfer threads so normal key handling does no GET.
            root = prefix.rstrip("/")
            self._remember_root(root, root)
            return set()

        # Some S3-compatible stores ignore conditional writes. A listing also
        # protects stored aliases, which occupy a different key than the PUT.
        objects = dict(self.iter_objects(prefix))
        for name in list(objects):
            if name.endswith(self.link_suffix):
                objects.setdefault(name.removesuffix(self.link_suffix), None)
        return objects

    def replace(self, name, content, etag):
        # boto3 runs multipart completion on another thread. Bind the ETag
        # to this transfer's thread-local client and exact key, never to
        # global session state or a thread-local variable on the caller.
        key = self._normalize_name(name)
        events = self.bucket.meta.client.meta.events

        def require_version(params, **kwargs):
            if params["Key"] == key and params["Bucket"] == self.bucket_name:
                params.pop("IfNoneMatch", None)
                params["IfMatch"] = etag

        hooks = ("before-parameter-build.s3.PutObject", "before-parameter-build.s3.CompleteMultipartUpload")
        for hook in hooks:
            events.register_last(hook, require_version)
        try:
            return self.save(name, content)
        finally:
            for hook in hooks:
                events.unregister(hook, require_version)

    @property
    def bucket(self):
        # Django-storages caches one Bucket across threads, but boto3 resources
        # belong to their creating thread. Use its thread-local connection.
        connection: Any = self.connection
        return connection.Bucket(self.bucket_name)

    def sha256(self, name):
        # Compare an existing key without spooling a whole video to disk.
        def fetch(key):
            return self.bucket.Object(self._normalize_name(key)).get()["Body"]

        digest = hashlib.sha256()
        with closing(self._read(name, fetch)) as body:
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                digest.update(chunk)
        return digest.digest()

    def iter_objects(self, prefix):
        # Keep the logical name even when a legacy snapshot has a directory link.
        remote_prefix = self._normalize_name(prefix)
        pages = self.bucket.meta.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket_name, Prefix=remote_prefix)
        for page in pages:
            for obj in page.get("Contents", ()):
                yield prefix + obj["Key"].removeprefix(remote_prefix), obj

    def read_link(self, key):
        try:
            response = self.bucket.Object(key + self.link_suffix).get(Range="bytes=0-4095")
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return None
            raise
        with closing(response["Body"]) as body:
            return body.read().decode("utf-8")

    @cached_property
    def _snapshot_roots(self):
        return OrderedDict()

    def _remember_root(self, root, resolved):
        with self._roots_lock:
            self._snapshot_roots[root] = resolved
            self._snapshot_roots.move_to_end(root)
            if len(self._snapshot_roots) > 4096:
                self._snapshot_roots.popitem(last=False)
        return resolved

    def snapshot_root(self, root):
        # A concurrent insert could evict this key between lookup and promotion.
        # Only lock the in-memory operations, never the S3 request below.
        with self._roots_lock:
            if resolved := self._snapshot_roots.get(root):
                self._snapshot_roots.move_to_end(root)
                return resolved
        # A single directory link covers all outputs for the snapshot.
        target = self.read_link(super()._normalize_name(root))
        return self._remember_root(root, linked_snapshot(root, target) if target is not None else root)

    def linked_output(self, name):
        from archivebox.misc.archive_ownership import snapshot_location

        # Some plugins reference another retained file (e.g. an article's
        # images) via a relative symlink. A link cannot grant access outside
        # the authorized snapshot, even when the destination exists in B2.
        target = self.read_link(self._normalize_name(name))
        if not target:
            raise FileNotFoundError(name)
        root, _ = snapshot_location(CONSTANTS.ARCHIVE_DIR / name)
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
        if not valid_name(relative) or not (CONSTANTS.ARCHIVE_DIR / relative).is_relative_to(root):
            raise SuspiciousFileOperation(name)
        return relative

    def _read(self, name, read):
        # Stored links may form a chain, e.g. article image -> response by URL ->
        # response by ID. Validate *each* hop and bound even malformed chains.
        seen = set()
        for _ in range(16):
            if name in seen:
                break
            seen.add(name)
            try:
                return read(name)
            except FileNotFoundError:
                pass
            except ClientError as exc:
                # boto3 creates distinct exception classes per client. The
                # bucket and this worker thread can use different clients.
                if exc.response["Error"]["Code"] not in {"NoSuchKey", "404"}:
                    raise
            name = self.linked_output(name)
        raise SuspiciousFileOperation("Cyclic or excessive archive links")

    def _open(self, name, mode="rb"):
        original = super()._open
        if mode not in {"r", "rb", "rt"}:
            return original(name, mode)
        return self._read(name, lambda key: original(key, mode))

    def exists(self, name):
        # A materialized link must never be written back as a second object.
        return super().exists(name) or super().exists(name + self.link_suffix)

    def open_range(self, name, start, stop):
        def fetch(key):
            obj = self.bucket.Object(self._normalize_name(key))
            return obj.get(Range=f"bytes={start}-{stop - 1}")["Body"]

        return self._read(name, fetch)

    def _normalize_name(self, name):
        from archivebox.misc.archive_ownership import snapshot_location

        try:
            root, _ = snapshot_location(CONSTANTS.ARCHIVE_DIR / name)
        except ValueError:
            return super()._normalize_name(name)
        prefix = root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
        if "/" in prefix:
            name = self.snapshot_root(prefix) + name[len(prefix) :]
        return super()._normalize_name(name)
