"""Use recorded snapshot metadata until replay actually needs bytes."""

import asyncio
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from abx_plugins.plugins.base.django import RangedFileReader

from .backends import archive_storage, valid_name


@dataclass(frozen=True)
class RecordedOutput:
    st_mode: int
    st_size: int
    st_mtime: float


def recorded_output(snapshot, root, relative, *, fetch=False):
    storage = archive_storage()
    if relative and not valid_name(relative):
        return None
    if root not in snapshot.storage_path_candidates():
        return None
    name = (root / relative).relative_to(storage.location).as_posix()
    rows = storage.recorded(name).filter(snapshot=snapshot)
    size = rows.filter(path=name).values_list("size", flat=True).first()
    timestamp = snapshot.modified_at.timestamp()
    if size is not None:
        return RecordedOutput(stat.S_IFREG, size, timestamp)
    if rows.filter(path__startswith=name + "/").exists():
        return RecordedOutput(stat.S_IFDIR, 0, timestamp)
    # A DB-only import lacks top-level files and plugin symlinks. Only a
    # direct GET for those bytes may fetch an unrecorded name. Never probe
    # the network for speculative paths, listings, HEAD or hidden files.
    if fetch and relative and not any(part.startswith(".") for part in relative.split("/")):
        storage.restore(name, recorded=False)
    return None


def directory_entries(snapshot, directory, local):
    storage = archive_storage()
    prefix = directory.relative_to(storage.location).as_posix()
    names = {path.name for path, _ in local}
    for relative, size in storage.children(prefix):
        child, separator, _ = relative.partition("/")
        if child in names or child.startswith(".") or not valid_name(relative):
            continue
        names.add(child)
        mode = stat.S_IFDIR if separator else stat.S_IFREG
        yield directory / child, RecordedOutput(mode, size, snapshot.modified_at.timestamp())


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

    def open(self):
        # Start the GET before committing response headers. Stale manifests
        # and broken links must produce a 404 instead of a truncated HTTP 200.
        remote = archive_storage().remote
        if hasattr(remote, "open_range") and self.stop > self.start:
            self.body = _downloads.submit(remote.open_range, self.name, self.start, self.stop).result()

    def __iter__(self):
        if self.stop <= self.start:
            return
        remote = archive_storage().remote
        if not hasattr(remote, "open_range"):
            with remote.open(self.name, "rb") as source:
                yield from RangedFileReader(source, self.start, self.stop)
            return
        try:
            yield from self.body.iter_chunks(chunk_size=self.block_size)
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
        if self.body is not None:
            self.body.close()
            self.body = None
