"""Use recorded metadata until the client requests file contents."""

import asyncio
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from abx_plugins.plugins.base.django import RangedFileReader
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage

from .backends import archive_storage, link_destination, read_remote, valid_name


@dataclass(frozen=True)
class RecordedOutput:
    st_mode: int
    st_size: int
    st_mtime: float
    mimetype: str = ""
    superseded: bool = False


def recorded_snapshot_files(root):
    """Resolve a document's dependencies against the same snapshot as its URL."""
    from itertools import batched

    from django.conf import settings

    if "archive_remote" not in settings.STORAGES:
        return None
    storage = archive_storage()
    if not root.is_relative_to(storage.location):
        return None
    prefix = root.relative_to(storage.location).as_posix() + "/"

    def lookup(paths, *, restore=False):
        # File keys are exact, including on SQLite. Don't stat every image or
        # list the bucket just to decide which URLs can be rewritten.
        keys = {prefix + path for path in paths if valid_name(path)}
        rows = storage.recorded(prefix.rstrip("/"))
        if rows is None:
            return set()
        found = {key for batch in batched(keys, 500) for key in rows.filter(path__in=batch).values_list("path", flat=True)}
        if restore:
            for key in found:
                storage.restore(key, recorded=False)
        return {key[len(prefix) :] for key in found}

    return lookup


def fallback_files(rows, prefix, relative, case_sensitive):
    from django.db.models import BinaryField, F, Q
    from django.db.models.functions import Cast, Length, Substr

    name = prefix + relative
    if case_sensitive or not relative:
        return rows.filter(path__startswith=name + "/" if relative else prefix)
    # SQLite LIKE only folds ASCII. A Unicode key can even fold to an ASCII
    # request (K → k). Retain multibyte suffixes for Python casefold without
    # returning every unrelated ASCII entry in a large capture.
    suffix = Substr("path", len(prefix) + 1)
    rows = rows.alias(chars=Length(suffix), octets=Length(Cast(suffix, BinaryField())))
    return rows.filter(Q(path__iexact=name) | Q(path__istartswith=name + "/") | Q(octets__gt=F("chars")))


def recorded_output(request, snapshot, root, relative, *, case_sensitive=False):
    from .models import File

    if relative and not valid_name(relative):
        return None
    if root not in snapshot.storage_path_candidates():
        return None
    prefix = root.relative_to(archive_storage().location).as_posix() + "/"
    timestamp = snapshot.modified_at.timestamp()
    rows = File.objects.filter(snapshot=snapshot)
    # Cache only small inventories for repeated fallback probes. Once we
    # know the capture is large, always query exact keys before case folding.
    cache = request.__dict__.setdefault("_archivebox_recorded_files", {})
    files = cache.get(snapshot.pk)
    if files is None:
        name = prefix + relative
        if relative:
            # An alias can have no suffix at all. Carry its recorded type in
            # the exact lookup so image requests need no extra query or GET.
            entry = rows.filter(path=name).values_list("size", "mimetype").first()
            if entry is not None:
                return relative, RecordedOutput(stat.S_IFREG, entry[0], timestamp, entry[1])
        if snapshot.pk not in cache:
            page = list(rows.values_list("path", "size")[:65])
            files = cache[snapshot.pk] = page if len(page) <= 64 else None
        if files is None:
            rows = fallback_files(rows, prefix, relative, case_sensitive)
            files = rows.values_list("path", "size").iterator()
    folded = relative.casefold()
    depth = relative.count("/") + 1 if relative else 0
    match = None
    for key, size in files:
        if not key.startswith(prefix):
            continue
        name = key[len(prefix) :]
        if not valid_name(name):
            continue
        parts = name.split("/", depth)
        candidate = "/".join(parts[:depth])
        exact = candidate == relative
        if not exact and (case_sensitive or candidate.casefold() != folded):
            continue
        directory = len(parts) > depth
        info = RecordedOutput(stat.S_IFDIR if directory else stat.S_IFREG, 0 if directory else size, timestamp)
        if exact:
            return candidate, info
        if match is None or candidate < match[0]:
            match = candidate, info
    return match


def directory_entries(request, snapshot, directory, local):
    storage = archive_storage()
    prefix = directory.relative_to(storage.location).as_posix()
    names = {path.name for path, _ in local}
    files = request.__dict__.get("_archivebox_recorded_files", {}).get(snapshot.pk)
    if files is None:
        from .models import File

        files = File.objects.filter(snapshot=snapshot, path__startswith=prefix + "/").values_list("path", "size").iterator()
    for key, size in files:
        if not key.startswith(prefix + "/"):
            continue
        relative = key[len(prefix) + 1 :]
        child, separator, _ = relative.partition("/")
        if child in names or child.startswith(".") or not valid_name(relative):
            continue
        names.add(child)
        mode = stat.S_IFDIR if separator else stat.S_IFREG
        yield directory / child, RecordedOutput(mode, 0 if separator else size, snapshot.modified_at.timestamp())


# Keep blocking S3 socket reads out of the executor used by ASGI for local
# files. Cold requests queue here without occupying a local file worker.
_downloads = ThreadPoolExecutor(max_workers=4, thread_name_prefix="archive-storage")


class RemoteFileReader(RangedFileReader):
    """Ask B2 for the requested bytes only, including WACZ and video seeks."""

    def __init__(self, path: Path):
        storage = archive_storage()
        self.name = path.relative_to(storage.location).as_posix()
        self.start = self.stop = 0
        self.body = None
        self.first_chunk = None
        self.iterator = None

    def open_file(self):
        remote = archive_storage().remote
        if remote is None:
            raise FileNotFoundError(self.name)
        name = self.name
        if isinstance(remote, FileSystemStorage):
            # FileSystemStorage.open follows arbitrary native symlinks. Apply
            # the same per-hop boundary as S3 before opening the final body.
            for _ in range(16):
                path = Path(remote.path(name))
                if path.parent.resolve() != path.parent:
                    raise SuspiciousFileOperation(name)
                if not path.is_symlink():
                    break
                name = link_destination(name, os.readlink(path))
            else:
                raise SuspiciousFileOperation(name)
        return remote.open(name, "rb")

    def _prime(self):
        chunks = iter(RangedFileReader(self.open_file(), self.start, self.stop))
        first = next(chunks, None)
        if first is None:
            raise FileNotFoundError(self.name)
        return first, chunks

    def open(self, open_source=None):
        # Some storage backends don't check for missing bytes until the first
        # read. Start that read before committing headers, but keep at most one
        # chunk and use the same iterator to deliver the rest.
        if self.stop <= self.start:
            return
        remote = archive_storage().remote
        open_range = getattr(remote, "open_range", None)
        try:
            if open_range is not None:
                self.body = read_remote(self.name, lambda: _downloads.submit(open_range, self.name, self.start, self.stop).result())
            else:
                self.first_chunk, self.iterator = read_remote(self.name, lambda: _downloads.submit(self._prime).result())
        except (FileNotFoundError, SuspiciousFileOperation):
            # The bucket cannot resolve a local-only target or authorize
            # another snapshot. Only the request's normal pinned open can
            # do both. Keep its range and validate before sending headers.
            if open_source is None:
                raise
            self.iterator = iter(RangedFileReader(open_source(), self.start, self.stop))
            self.first_chunk = next(self.iterator, None)
            if self.first_chunk is None:
                raise FileNotFoundError(self.name)

    def __iter__(self):
        if self.stop <= self.start:
            return
        try:
            if self.iterator is not None:
                assert self.first_chunk is not None
                yield self.first_chunk
                yield from self.iterator
            elif self.body is not None:
                yield from self.body.iter_chunks(chunk_size=self.block_size)
            else:
                raise ValueError("Remote file is not open")
        finally:
            self.close()

    async def stream(self):
        loop = asyncio.get_running_loop()
        chunks = iter(self)
        try:
            while True:
                read = loop.run_in_executor(_downloads, next, chunks, None)
                try:
                    chunk = await asyncio.shield(read)
                except asyncio.CancelledError:
                    # Don't close the socket concurrently with a running read.
                    await asyncio.gather(read, return_exceptions=True)
                    raise
                if chunk is None:
                    break
                yield chunk
        finally:
            await loop.run_in_executor(_downloads, chunks.close)

    def close(self):
        if self.iterator is not None:
            getattr(self.iterator, "close")()
            self.iterator = self.first_chunk = None
        if self.body is not None:
            self.body.close()
            self.body = None
