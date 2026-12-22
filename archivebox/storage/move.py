"""Move a known snapshot between storage layouts under its upload claim."""

import hashlib
import os
import re
from concurrent.futures import wait
from contextlib import closing
from itertools import batched
from pathlib import Path

from django.core.files.storage import FileSystemStorage

from .backends import valid_name
from .s3 import ArchiveS3Storage, linked_snapshot


def move_snapshot(remote, prefixes, *, check, require_index):
    from .maintenance import remote_files
    from .workers import _small_s3_uploads

    target, *sources = prefixes
    s3 = isinstance(remote, ArchiveS3Storage)
    alias = None
    if s3:
        # Bypass old directory redirects for both sides of a move. Otherwise
        # verification could compare the source object with itself.
        root = target.rstrip("/")
        base = remote._normalize_name(root, resolve=False)
        alias = remote.read_link(base)
        if alias is not None:
            sources.append(linked_snapshot(root, alias) + "/")

    def listing(prefix):
        if s3:
            objects = remote.iter_objects(prefix, resolve=False)
        else:
            objects = ((name, {"Size": size, "Key": name}) for name, size in remote_files(remote, prefix))
        result = {}
        for name, obj in objects:
            if name == prefix and not obj["Size"]:
                continue
            if not name.startswith(prefix) or not valid_name(name) or name in result:
                raise ValueError(f"Invalid object in {prefix}")
            # LIST may report a different LastModified for identical bytes.
            # Compare the object identity and size, not listing timestamps.
            result[name] = {key: obj[key] for key in ("Key", "Size", "ETag") if key in obj}
        return result

    current = listing(target)
    old = {p: listing(p) for p in dict.fromkeys(sources) if p != target}
    if not any(old.values()) and alias is None:
        if s3:
            remote._remember_root(root, root)
        return current
    if require_index and not any(
        objects.get(prefix + name, {}).get("Size")
        for prefix, objects in [(target, current), *old.items()]
        for name in ("index.jsonl", "index.json")
    ):
        raise FileNotFoundError(f"Missing index.jsonl for {target}")

    def digest(obj):
        if s3:
            body = remote.transfer_client.get_object(Bucket=remote.bucket_name, Key=obj["Key"])["Body"]
            with closing(body):
                return remote._body_digest(body)
        with remote.open(obj["Key"], "rb") as body:
            return hashlib.file_digest(body, "sha256").digest()

    def verify(source, dest):
        if source["Size"] != dest["Size"]:
            raise FileExistsError(dest["Key"])
        # Multipart and provider-specific ETags may differ for identical
        # contents. Stream those comparisons without staging a local archive.
        if s3 and source["ETag"] == dest["ETag"] and re.fullmatch(r"[a-fA-F0-9]{32}", source["ETag"].strip('"')):
            return
        if digest(source) != digest(dest):
            raise FileExistsError(dest["Key"])

    def copy(source, name):
        if s3:
            client = remote.transfer_client
            key = remote._normalize_name(name, resolve=False)
            origin = {"Bucket": remote.bucket_name, "Key": source["Key"]}
            if source["Size"] >= 5_000_000_000:
                client.copy(origin, remote.bucket_name, key)
            else:
                client.copy_object(Bucket=remote.bucket_name, Key=key, CopySource=origin)
        elif isinstance(remote, FileSystemStorage):
            path = Path(remote.path(name))
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(remote.path(source["Key"]), path)
        else:
            with remote.open(source["Key"], "rb") as stream:
                if remote.save(name, stream) != name:
                    raise FileExistsError(name)

    plan = {}
    for prefix, objects in old.items():
        for key, source in objects.items():
            name = target + key.removeprefix(prefix)
            if name in current or name in plan:
                verify(source, current.get(name) or plan[name])
            else:
                plan[name] = source

    # Check all known conflicts before starting any copy. If interrupted,
    # already verified destination objects become no-ops on the next pass.
    for batch in batched(plan.items(), 64):
        check()
        if s3:
            futures = [_small_s3_uploads.submit(copy, obj, name) for name, obj in batch]
            wait(futures)
            for future in futures:
                future.result()
        else:
            for name, obj in batch:
                copy(obj, name)
    published = listing(target)
    for name, obj in plan.items():
        verify(obj, published[name])
    for name, obj in current.items():
        if published.get(name) != obj:
            raise OSError(f"Destination changed during migration: {name}")
    for prefix, objects in old.items():
        if objects and listing(prefix) != objects:
            raise OSError(f"Source changed during migration: {prefix}")
    check()
    if s3 and alias is not None:
        if remote.read_link(base) != alias or not published:
            raise OSError(f"Changed or empty directory link: {target}")
        remote.transfer_client.delete_object(Bucket=remote.bucket_name, Key=base + remote.link_suffix)
    if s3:
        remote._remember_root(root, root)
    # A failed delete leaves the verified target intact. Repeating the
    # move checks it again and retires only the remaining source keys.
    for prefix, objects in old.items():
        keys = sorted(objects, key=lambda name: name in (prefix + "index.jsonl", prefix + "index.json"))
        for batch in batched(keys, 500):
            check()
            if s3:
                response = remote.transfer_client.delete_objects(
                    Bucket=remote.bucket_name,
                    Delete={"Objects": [{"Key": objects[name]["Key"]} for name in batch], "Quiet": True},
                )
                if response.get("Errors"):
                    raise OSError(f"Could not retire all objects in {prefix}")
            else:
                for name in batch:
                    remote.delete(name)
        if objects and listing(prefix):
            raise OSError(f"Source still present after migration: {prefix}")
    return published
