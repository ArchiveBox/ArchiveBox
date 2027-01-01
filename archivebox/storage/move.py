"""Move a known snapshot between storage layouts under its upload claim."""

import hashlib
import os
import re
from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import closing
from itertools import batched
from pathlib import Path

from django.core.files.storage import FileSystemStorage

from .backends import valid_name
from .s3 import ArchiveS3Storage, linked_snapshot


def move_snapshot(remote, prefixes, *, check, require_index, manifest=None, staged=None):
    from .maintenance import remote_files
    from django_filesystem_migrations.uploads import small_uploads

    target, *sources = prefixes
    s3 = isinstance(remote, ArchiveS3Storage)
    root = target.rstrip("/")
    base = remote._normalize_name(root, resolve=False) if s3 else None
    alias = None

    def listing(prefix):
        if s3:
            # Follow no redirects: verification could compare a source with itself.
            objects = remote.iter_objects(prefix, resolve=False)
        else:
            objects = ((name, {"Size": size, "Key": name}) for name, size in remote_files(remote, prefix))
        result = {}
        for name, obj in objects:
            # Rclone wrote zero-byte S3 directory markers at every depth.
            # Keep source markers in the verified delete set, never in File.
            marker = s3 and not obj["Size"] and name.endswith("/")
            if not name.startswith(prefix) or not valid_name(name[:-1] if marker else name) or name in result:
                raise ValueError(f"Invalid object in {prefix}")
            if marker and prefix == target:
                continue
            # The uploader reuses this LIST and needs LastModified to protect
            # outputs written after a rerun began.
            result[name] = obj
        return result

    def unchanged(before, after):
        # LIST timestamps can vary for identical bytes. Ignore them only
        # when comparing inventories, never when deciding to replace a file.
        return all(
            name in after and all(obj.get(key) == after[name].get(key) for key in ("Key", "Size", "ETag")) for name, obj in before.items()
        )

    if s3:
        # The alias and the three physical prefixes are independent reads.
        # Keep writes behind the complete inventory and conflict checks.
        link = small_uploads.submit(remote.read_link, base)
        reads = {p: small_uploads.submit(listing, p) for p in dict.fromkeys([target, *sources])}
        alias = link.result()
        if alias is not None:
            source = linked_snapshot(root, alias) + "/"
            if source not in reads:
                reads[source] = small_uploads.submit(listing, source)
        current = reads.pop(target).result()
        old = {p: future.result() for p, future in reads.items()}
    else:
        current = listing(target)
        old = {p: listing(p) for p in dict.fromkeys(sources) if p != target}
    if staged is not None and (current or alias):
        raise FileExistsError(target)
    if manifest is not None or staged is not None:
        from .cleanup import DELETED_AT

        # LIST can be newer than discovery. An intervening deletion vetoes
        # the copy even if the worker already read the old index.
        if any(prefix + DELETED_AT in objects for prefix, objects in [(target, current), *old.items()]):
            raise ValueError("Snapshot deletion is pending")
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
        if hasattr(remote, "sha256"):
            return remote.sha256(obj["Key"])
        with remote.open(obj["Key"], "rb") as body:
            # Some Django backends only open the actual stream on read().
            # file_digest can bypass that via readinto on an empty buffer.
            digest = hashlib.sha256()
            while chunk := body.read(1024 * 1024):
                digest.update(chunk)
            return digest.digest()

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
            if key.endswith("/"):
                continue
            name = target + key.removeprefix(prefix)
            if name in current or name in plan:
                verify(source, current.get(name) or plan[name])
            else:
                plan[name] = source

    # Check all known conflicts before starting any copy. If interrupted,
    # already verified destination objects become no-ops on the next pass.
    pending = set()
    try:
        for i, (name, obj) in enumerate(plan.items()):
            # Keep the same bounded window and claim checks, but refill idle
            # workers immediately. A slow B2 copy used to block the next 64.
            if len(pending) == 64:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
            if i % 64 == 0:
                check()
            if s3:
                pending.add(small_uploads.submit(copy, obj, name))
            else:
                copy(obj, name)
        for future in pending:
            future.result()
    finally:
        # Never release the upload claim with copies still in flight.
        for future in pending:
            future.cancel()
        wait(pending)
    published = listing(target)
    for name, obj in plan.items():
        verify(obj, published[name])
    if not unchanged(current, published):
        raise OSError(f"Destination changed during migration: {target}")
    for prefix, objects in old.items():
        if objects:
            remaining = listing(prefix)
            if len(remaining) != len(objects) or not unchanged(objects, remaining):
                raise OSError(f"Source changed during migration: {prefix}")
    check()
    if staged is not None:
        # Ownership changes span a database commit. Keep the old keys until
        # the worker publishes the new owner and all File paths together.
        staged.extend(
            (name, target + name.removeprefix(prefix)) for prefix, objects in old.items() for name in objects if not name.endswith("/")
        )
        return published
    if base is not None and alias is not None:
        if remote.read_link(base) != alias or not published:
            raise OSError(f"Changed or empty directory link: {target}")
        remote.transfer_client.delete_object(Bucket=remote.bucket_name, Key=base + remote.link_suffix)
    if s3:
        remote._remember_root(root, root)
    if manifest is not None and (index := target + manifest.name) not in published:
        from django.core.files import File

        # Publish the converted index last, before retiring the old prefix.
        # If publication fails the timestamp stays discoverable for retry.
        check()
        with manifest.open("rb") as body:
            if remote.save(index, File(body)) != index:
                raise FileExistsError(index)
        published[index] = {"Size": remote.size(index)}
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
