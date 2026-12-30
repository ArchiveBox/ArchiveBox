import asyncio
import errno
import html
import hashlib
import json
import mimetypes
import os
import posixpath
import queue
import re
import stat
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.exceptions import SuspiciousFileOperation
from django.http import Http404, HttpResponse, HttpResponseNotModified, JsonResponse, StreamingHttpResponse
from django.template import TemplateDoesNotExist, loader
from django.template.backends.django import Template as DjangoTemplate
from django.utils._os import safe_join
from django.utils.cache import get_conditional_response, patch_vary_headers
from django.utils.http import content_disposition_header, http_date
from django.utils.translation import gettext as _
from django.views import static
from markdown import markdown

from archivebox.config.common import get_config
from archivebox.core.context_processors import get_static_cache_key
from archivebox.core.replay_timing import REPLAY_PREHEADER_CANCELLED, measure_replay_io, measure_replay_phase
from archivebox.misc.logging_util import printable_filesize
from archivebox.misc.replay_open import (
    REPLAY_CASEFOLD_PATH,
    REPLAY_OPEN_FILES,
    REPLAY_SCAN_DIRECTORY,
    DirectoryEntryStat,
    ReplayOpenCancelled,
    casefold_archive_path,
    is_fuse_path,
    scan_directory_entries,
)
from abx_plugins.plugins.base.html import Resources
from abx_plugins.plugins.base.django import RangedFileReader, _is_asgi_request, _stream_ranged_file_async
from archivebox.plugins.discovery import (
    add_document_metadata,
    get_document_hooks,
    get_file_previewer,
    get_file_previewers,
    render_plugin_file_preview,
    render_plugin_full_response,
    rewrite_saved_document,
)

DIRECTORY_PREVIEW_MAX_BYTES = 100 * 1024
# Explicit preview requests can display source even when the OS maps its
# suffix to application/octet-stream. Raw responses retain their original MIME.
CODE_PREVIEW_EXTS = tuple(
    ".json .jsonld .jsonl .ndjson .log .conf .cfg .ini .env .toml .yaml .yml .xml .sh .bash .zsh .py .js .jsx .mjs .cjs .tsx .css "
    ".sql .c .h .cpp .hpp .go .rs .rb .java .php .swift .kt .lua .pl .ps1 .diff .patch".split(),
)
FAVICON_CACHE_CONTROL = "public, max-age=31536000, s-maxage=31536000, immutable"
TRANSFORMED_HTML_PREVIEW_STYLE = """<style id="archivebox-static-html-preview-style">
html {
    width: 100%;
    min-width: 100%;
    background: #fff;
}
body {
    box-sizing: border-box;
    width: min(100%, 72rem);
    max-width: none;
    min-height: 100vh;
    margin: 0 auto;
    padding: clamp(1rem, 3vw, 2rem);
    background: #fff;
    color: #111827;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    line-height: 1.55;
}
body > * {
    max-width: 100%;
}
img:not([width]):not([height]) {
    max-width: min(100%, 12rem);
    max-height: 12rem;
    width: auto;
    height: auto;
    object-fit: contain;
}
a > img:not([width]):not([height]) {
    max-width: min(100%, 2.5rem);
    max-height: 2.5rem;
}
</style>"""


def _load_file_inventory(snapshot_dir: Path) -> dict | None:
    from archivebox.plugins.discovery import get_snapshot_file_inventory

    try:
        return get_snapshot_file_inventory(snapshot_dir)
    except (OSError, TypeError, ValueError):
        return None


def _hash_for_path(document_root: Path, rel_path: str) -> str | None:
    file_map = _load_file_inventory(document_root)
    if not file_map:
        return None
    return file_map.get(rel_path, {}).get("hash")


def _resolve_existing_path(path: Path, *, request=None, operation=None, strict: bool = False) -> Path | None:
    # Linux can resolve an existing path in one kernel lookup. Path.resolve()
    # instead lstats every ancestor, turning each range request into repeated
    # FUSE metadata calls. O_PATH never opens a device/FIFO for reading.
    if not hasattr(os, "O_PATH"):
        return path.resolve(strict=True) if strict else None
    isolated = False
    try:
        flags = os.O_PATH | os.O_CLOEXEC
        isolated = _use_replay_open_process(request, operation, path)
        if isolated:
            assert request is not None
            fd = request.scope[REPLAY_OPEN_FILES](path, flags, operation)
        else:
            fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        # A failed isolated lookup must not fall back to blocking the web thread.
        if strict and isolated:
            raise
    else:
        try:
            return Path(os.readlink(f"/proc/self/fd/{fd}"))
        except FileNotFoundError:
            # Linux environments without procfs retain the portable check.
            if strict and isolated:
                raise
        finally:
            os.close(fd)
    return path.resolve(strict=True) if strict else None


def _authorize_shared_file(request):
    from archivebox.core.permissions import PERMISSIONS_PRIVATE, can_view_snapshot, get_snapshot_permissions

    def authorize(source):
        # A grant on the requested host only covers its own snapshot.
        # Background directory walks have no private replay authority.
        if get_snapshot_permissions(source) != PERMISSIONS_PRIVATE:
            return True
        if request is None:
            return False
        from archivebox.core.views import _has_replay_cookie

        return (hasattr(request, "user") and can_view_snapshot(request, source)) or _has_replay_cookie(request, source)

    return authorize


def _resolve_contained_path(root: Path, path: Path, *, resolved: Path | None = None, request=None, operation=None) -> Path:
    """Resolve links before reading outputs, including during an active capture."""
    # Capture tools can create links before post-processing cleans them up, so
    # enforce containment at read time. Callers pass a canonical root to avoid
    # resolving its ancestors again for every directory entry. Allow links
    # within that root: plugins legitimately share captured response files.
    try:
        resolved = resolved if resolved is not None else _resolve_existing_path(path, request=request, operation=operation)
        if resolved is None:
            try:
                parts = path.relative_to(root).parts
            except ValueError:
                parts = ("..",)
            if ".." in parts:
                resolved = path.resolve()
            else:
                resolved = path
                # The caller already resolved the root. Walk only the remaining
                # components: resolving the whole path again repeats every ancestor
                # lstat and GIL handoff for each replay range. Never cache this check:
                # a capture can replace an ordinary file or directory with a link.
                current = root
                for part in parts:
                    current /= part
                    try:
                        is_link = stat.S_ISLNK(os.lstat(current).st_mode)
                    except (FileNotFoundError, NotADirectoryError):
                        # No descendant of a missing/non-directory component can
                        # be a symlink. Preserve the lexical path for the normal
                        # case-folded fallback without resolving every ancestor
                        # again (each lookup may hit remote archive storage).
                        break
                    if is_link:
                        resolved = path.resolve()
                        break
        if not resolved.is_relative_to(root):
            from archivebox.core.collection_dedupe import permitted_shared_file

            if permitted_shared_file(root, path, resolved, authorize=_authorize_shared_file(request)):
                return resolved
        relative = resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError) as err:
        raise Http404("Archive output is outside the document root or unavailable") from err
    # A harmless-looking alias can target private browser state inside the
    # root, so checking only the requested URL would miss this exclusion.
    if any(part.casefold() == ".persona" for part in relative.parts):
        raise Http404("Browser runtime files are not archive outputs")
    return resolved


def _use_replay_open_process(request, operation, fullpath):
    if operation is None or not getattr(request, "archivebox_replay_preheader_deadline", False):
        return False
    if request.scope[REPLAY_PREHEADER_CANCELLED]():
        raise ReplayOpenCancelled
    return is_fuse_path(fullpath)


def _validate_archive_root(request, original: Path, resolved: Path) -> None:
    if original == resolved:
        return

    from archivebox.config.constants import CONSTANTS
    from archivebox.misc.archive_ownership import archive_path_owner

    users = CONSTANTS.USERS_DIR
    owner = archive_path_owner(users, original)
    resolved_owner = archive_path_owner(users, resolved)
    if owner is not None and owner != resolved_owner:
        raise Http404("Archive output root is outside its user directory")
    if snapshot := getattr(request, "archivebox_snapshot", None):
        # A snapshot's root alias can only represent another layout of the same
        # row. Same-owner snapshots can still have different permissions.
        if resolved not in snapshot.storage_path_candidates():
            raise Http404("Archive output root is not a layout of this snapshot")


@contextmanager
def _open_archive_path(
    document_root: str | Path,
    rel_path: str,
    *,
    case_sensitive: bool = False,
    request=None,
    measure_output_lookup: bool = True,
):
    """Pin one output and validate its actual target before reading any bytes."""
    root = Path(os.path.abspath(document_root))
    rel_path = posixpath.normpath(rel_path).lstrip("/") if rel_path else ""
    fullpath = Path(safe_join(root, rel_path))
    if any(part.casefold() == ".persona" for part in Path(rel_path).parts):
        raise Http404("Browser runtime files are not archive outputs")
    snapshot = request.__dict__.get("archivebox_snapshot") if request is not None and "archive_remote" in settings.STORAGES else None
    if request is not None and snapshot is not None:
        # A cold miss can use recorded metadata for HEAD, listings and ranges.
        # Local hits continue through the pinned inode path below.
        if not fullpath.exists() and fullpath.is_symlink():
            # A local symlink can outlive its cached target. A remote range
            # request for the symlink name would miss a local-only entry.
            from archivebox.storage.backends import archive_storage

            storage = archive_storage()
            storage.restore(fullpath.relative_to(storage.location).as_posix(), recorded=False, authorize=_authorize_shared_file(request))
        if not fullpath.exists():
            from archivebox.storage.replay import recorded_output

            match = recorded_output(request, snapshot, root, rel_path, case_sensitive=case_sensitive)
            if match is not None:
                rel_path, info = match
                fullpath = Path(safe_join(root, rel_path))
                if not fullpath.exists():
                    yield fullpath, rel_path, root, None, info
                    return
            elif (
                request.method == "GET"
                and rel_path
                and not request.GET.get("files")
                and request.path.rstrip("/").endswith("/" + rel_path)
                and root in snapshot.storage_path_candidates()
                and not any(part.startswith(".") for part in rel_path.split("/"))
            ):
                # A DB-only import can lack receipts and plugin aliases. Try
                # local case variants before fetching an explicit unlisted GET.
                from archivebox.storage.backends import archive_storage

                local_match = None
                if not case_sensitive:
                    with suppress(FileNotFoundError):
                        local_match = casefold_archive_path(root, rel_path)
                if local_match:
                    fullpath, rel_path = local_match
                else:
                    storage = archive_storage()
                    storage.restore(
                        fullpath.relative_to(storage.location).as_posix(),
                        recorded=False,
                        authorize=_authorize_shared_file(request),
                    )
    with ExitStack() as handles:
        with measure_replay_phase(request if measure_output_lookup else None, "output_lookup"):
            if hasattr(os, "O_PATH"):
                flags = os.O_PATH | os.O_CLOEXEC
                with measure_replay_io(request, "output_path_open") as operation:
                    isolated = _use_replay_open_process(request, operation, fullpath)
                    if isolated and request is not None and not case_sensitive and rel_path:
                        fullpath, rel_path, fd = request.scope[REPLAY_CASEFOLD_PATH](root, rel_path, flags, operation)
                    elif isolated and request is not None:
                        fd = request.scope[REPLAY_OPEN_FILES](fullpath, flags, operation)
                    else:
                        try:
                            fd = os.open(fullpath, flags)
                        except (FileNotFoundError, NotADirectoryError):
                            if case_sensitive:
                                raise
                            fd = None
                if fd is None:
                    with measure_replay_io(request, "casefold_lookup"):
                        fullpath, rel_path = casefold_archive_path(root, rel_path)
                    with measure_replay_io(request, "output_path_open"):
                        fd = os.open(fullpath, flags)
                handles.callback(os.close, fd)
                pinned = Path(f"/proc/self/fd/{fd}")
                with measure_replay_io(request, "validate_output_target") as operation:
                    resolved = Path(os.readlink(pinned))
                    original_root = root
                    if not rel_path:
                        root = resolved
                    elif not resolved.is_relative_to(root):
                        # Resolve a legacy root alias only when the opened inode differs
                        # from its lexical path. Ordinary roots need no separate lookup.
                        root = cast(Path, _resolve_existing_path(root, request=request, operation=operation, strict=True))
                    _validate_archive_root(request, original_root, root)
                    fullpath = _resolve_contained_path(root, fullpath, resolved=resolved, request=request)
                with measure_replay_io(request, "output_inode_stat"):
                    info = os.fstat(fd)
            else:
                with measure_replay_io(request, "validate_output_target"):
                    resolved_root = root.resolve(strict=True)
                    _validate_archive_root(request, root, resolved_root)
                    root = resolved_root
                    fullpath = Path(safe_join(root, rel_path))
                try:
                    with measure_replay_io(request, "validate_output_target"):
                        fullpath = _resolve_contained_path(root, fullpath, request=request)
                    with measure_replay_io(request, "output_inode_stat"):
                        info = fullpath.stat()
                except (FileNotFoundError, NotADirectoryError):
                    if case_sensitive:
                        raise
                    with measure_replay_io(request, "casefold_lookup"):
                        fullpath, rel_path = casefold_archive_path(root, rel_path)
                    with measure_replay_io(request, "validate_output_target"):
                        fullpath = _resolve_contained_path(root, fullpath, request=request)
                    with measure_replay_io(request, "output_inode_stat"):
                        info = fullpath.stat()
                pinned = fullpath
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise Http404("Archive output is not a file or directory")
        # A paused crawl can finish on a different machine. The old hook's
        # output may still exist here, even with the exact same size. Only
        # an already published file whose producer started AFTER this inode
        # changed can supersede it. Directory times, scan order and upload
        # times cannot establish that. Never replace files during a read.
        # This check belongs on an actual file request, never the snapshot
        # detail page. Restored copies newer than the seal need no query.
        if snapshot is not None and stat.S_ISREG(info.st_mode) and info.st_ctime < snapshot.modified_at.timestamp():
            from archivebox.storage.backends import archive_storage
            from archivebox.storage.models import File
            from archivebox.storage.replay import RecordedOutput

            requested = root / rel_path
            name = requested.relative_to(archive_storage().location).as_posix()
            changed = datetime.fromtimestamp(info.st_ctime, UTC)
            newer = (
                File.objects.filter(snapshot=snapshot, path=name, process__started_at__gt=changed)
                .values_list("size", "mimetype", "process__started_at")
                .first()
            )
            if newer:
                size, mime, started = newer
                yield requested, rel_path, root, None, RecordedOutput(stat.S_IFREG, size, started.timestamp(), mime, superseded=True)
                return
        # procfs opens this checked inode even if the capture concurrently replaces
        # its filename. Keep the descriptor alive until the response owns a reader.
        yield fullpath, rel_path, root, pinned, info


def _resolve_archive_path(
    document_root: str | Path,
    rel_path: str,
    *,
    case_sensitive: bool = False,
    request=None,
) -> tuple[Path, str, Path, bool]:
    """Return the contained output, URL path, canonical root, and availability."""
    try:
        # The preview already times the root choice and containment together.
        with _open_archive_path(
            document_root,
            rel_path,
            case_sensitive=case_sensitive,
            request=request,
            measure_output_lookup=False,
        ) as (path, relative, root, _pinned, _info):
            return path, relative, root, True
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        root = Path(os.path.abspath(document_root))
        return Path(safe_join(root, rel_path)), rel_path, root, False


def _cache_policy(config=None, **config_kwargs) -> str:
    config = config or get_config(resolve_plugins=False, **config_kwargs)
    return "public" if config.PERMISSIONS == "public" else "private"


def _format_direntry_timestamp(stat_result: os.stat_result | DirectoryEntryStat) -> str:
    timestamp = getattr(stat_result, "st_birthtime", stat_result.st_mtime) if sys.platform == "darwin" else stat_result.st_mtime
    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M")


def _safe_zip_stem(name: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("._-")
    return safe_name or "archivebox"


class _StreamingQueueWriter:
    """Expose a write-only file-like object so zipfile can stream into a queue."""

    def __init__(self, emit: Callable[[bytes], None]) -> None:
        self.emit = emit
        self.position = 0
        self.aborted = False

    def write(self, data: bytes) -> int:
        if data:
            if not self.aborted:
                self.emit(data)
            self.position += len(data)
        return len(data)

    def tell(self) -> int:
        return self.position

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False


def _iter_visible_files(root: Path, cancelled: threading.Event | None = None):
    """Yield non-hidden files in a stable order so ZIP output is deterministic."""

    if cancelled is not None and cancelled.is_set():
        return
    root = root.resolve()
    for current_root, dirnames, filenames in os.walk(root):
        # Empty directories and denied links never produce ZIP bytes, so queue
        # shutdown cannot stop their metadata reads. Check between entries to
        # release remote storage work as soon as an in-flight call returns.
        if cancelled is not None and cancelled.is_set():
            return
        dirnames[:] = sorted(dirname for dirname in dirnames if not dirname.startswith("."))
        directory = Path(current_root)
        try:
            if directory != root:
                directory = _resolve_contained_path(root, directory)
        except Http404:
            dirnames[:] = []
            continue
        for filename in sorted(name for name in filenames if not name.startswith(".")):
            if cancelled is not None and cancelled.is_set():
                return
            entry = directory / filename
            # os.walk skips directory links but still yields file links; ZIP
            # creation must not dereference those into files outside this tree.
            # As for directory listings, ordinary files need only one lstat;
            # resolving every file repeats the complete FUSE ancestor walk.
            try:
                metadata = entry.lstat()
                if stat.S_ISLNK(metadata.st_mode):
                    metadata = _resolve_contained_path(root, entry).stat()
            except (Http404, OSError):
                continue
            if stat.S_ISREG(metadata.st_mode):
                yield entry


def _iter_zip_files(root: Path, cancelled: threading.Event, remote: bool, included: set[str] | None):
    seen = set()
    for entry in _iter_visible_files(root, cancelled):
        if included is not None or remote:
            relative = entry.relative_to(root).as_posix()
            if included is not None and relative not in included:
                continue
            if remote:
                seen.add(relative)
        yield entry
    if not remote or cancelled.is_set():
        return

    from django.db import connections
    from archivebox.storage.backends import archive_storage, valid_name

    # Start sending local entries immediately. Downloading an entire B2
    # directory before returning headers can consume the replay deadline
    # and keep fetching files even after the browser has disconnected.
    storage = archive_storage()
    prefix = root.relative_to(storage.location).as_posix()
    try:
        for relative, _size in storage.children(prefix):
            if cancelled.is_set():
                return
            if included is not None and relative not in included:
                continue
            if relative in seen or not valid_name(relative) or any(part.startswith(".") for part in relative.split("/")):
                continue
            # Keep the same containment rules as the local walk. Do not
            # restore through a directory link into a sibling export.
            entry = root / relative
            try:
                if _resolve_contained_path(root, entry) != entry:
                    continue
                storage.restore(f"{prefix}/{relative}", recorded=False)
                if _resolve_contained_path(root, entry) != entry:
                    continue
            except (FileNotFoundError, Http404):
                # A manifest can retain files removed after capture.
                continue
            seen.add(relative)
            yield entry
    finally:
        # The ZIP producer owns a separate thread and its DB connection
        # outlives Django's request cleanup unless we close it here.
        connections.close_all()


def _build_directory_zip_response(
    fullpath: Path,
    path: str,
    *,
    is_archive_replay: bool,
    use_async_stream: bool,
    head_only: bool,
    mtime: float,
    config=None,
    remote: bool = False,
    included: set[str] | None = None,
) -> StreamingHttpResponse:
    root_name = _safe_zip_stem(fullpath.name or Path(path).name or "archivebox")
    output_queue: queue.Queue[bytes | BaseException | None] = queue.Queue(maxsize=8)
    cancelled = threading.Event()
    initial_chunk_target = 64 * 1024
    initial_chunk_wait = 0.05
    wake_consumer: Callable[[], None] | None = None

    def enqueue(chunk) -> None:
        output_queue.put(chunk)
        if wake_consumer is not None:
            wake_consumer()

    def close_stream() -> None:
        # Wake both a producer blocked on a full queue and an async adapter
        # waiting for its next chunk. Disconnected downloads own no more work.
        cancelled.set()
        output_queue.shutdown(immediate=True)
        if wake_consumer is not None:
            wake_consumer()

    def build_zip() -> None:
        # zipfile wants a write-only file object. Feed those bytes straight into
        # a queue so the response can stream them out as soon as they are ready.
        writer = _StreamingQueueWriter(enqueue)
        try:
            try:
                zip_file = zipfile.ZipFile(writer, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6)
                try:
                    for entry in _iter_zip_files(fullpath, cancelled, remote, included):
                        if cancelled.is_set():
                            break
                        rel_parts = entry.relative_to(fullpath).parts
                        arcname = Path(root_name, *rel_parts).as_posix()
                        zip_file.write(entry, arcname)
                except BaseException:
                    # Normal ZipFile cleanup writes a valid central directory
                    # even after a failed member. Omit it and preserve the failure.
                    writer.aborted = True
                    with suppress(Exception):
                        zip_file.close()
                    raise
                else:
                    zip_file.close()
            except queue.ShutDown:
                raise
            except Exception as err:
                # Catalog and remote backend errors must reach the reader.
                # A sentinel alone would silently return a partial archive.
                enqueue(err)
            finally:
                enqueue(None)
        except queue.ShutDown:
            # Closing the response also interrupts ZIP writes/error delivery.
            pass

    def start_zip() -> None:
        # Starting from the body iterator keeps an abandoned response from
        # launching a producer that no consumer can close.
        threading.Thread(target=copy_context().run, args=(build_zip,), name=f"zip-stream-{root_name}", daemon=True).start()

    def iter_zip_chunks():
        if head_only:
            return
        # Emit a meaningful first chunk quickly so browsers show the download
        # immediately instead of waiting on dozens of tiny ZIP header writes.
        first_chunk = bytearray()
        initial_deadline = time.monotonic() + initial_chunk_wait

        try:
            start_zip()
            while True:
                timeout = max(initial_deadline - time.monotonic(), 0) if len(first_chunk) < initial_chunk_target else None
                try:
                    chunk = output_queue.get(timeout=timeout) if timeout is not None else output_queue.get()
                except queue.Empty:
                    if first_chunk:
                        yield bytes(first_chunk)
                        first_chunk.clear()
                        continue
                    chunk = output_queue.get()

                if chunk is None:
                    if first_chunk:
                        yield bytes(first_chunk)
                    break
                if isinstance(chunk, BaseException):
                    raise chunk
                if len(first_chunk) < initial_chunk_target:
                    first_chunk.extend(chunk)
                    if len(first_chunk) >= initial_chunk_target or time.monotonic() >= initial_deadline:
                        yield bytes(first_chunk)
                        first_chunk.clear()
                    continue
                yield chunk
        except queue.ShutDown:
            return
        finally:
            close_stream()

    async def stream_zip_async():
        if head_only:
            # The transport suppresses HEAD body bytes, but Django would still
            # drive the iterator and compress the entire directory.
            return
        nonlocal wake_consumer
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        waiting = False

        def wake():
            # A fast producer doesn't need a callback for every buffered chunk.
            if waiting:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(ready.set)

        async def read_chunk():
            nonlocal waiting
            while True:
                # Clear before checking the queue so a concurrent put is
                # either visible here or wakes this wait without an executor.
                ready.clear()
                waiting = True
                try:
                    return output_queue.get_nowait()
                except queue.Empty:
                    await ready.wait()
                finally:
                    waiting = False

        wake_consumer = wake
        first_chunk = bytearray()
        deadline = loop.time() + initial_chunk_wait
        try:
            start_zip()
            while True:
                if first_chunk:
                    try:
                        async with asyncio.timeout_at(deadline):
                            chunk = await read_chunk()
                    except TimeoutError:
                        yield bytes(first_chunk)
                        first_chunk.clear()
                        continue
                else:
                    chunk = await read_chunk()

                if chunk is None:
                    if first_chunk:
                        yield bytes(first_chunk)
                    return
                if isinstance(chunk, BaseException):
                    raise chunk
                if loop.time() < deadline or first_chunk:
                    first_chunk.extend(chunk)
                    if len(first_chunk) >= initial_chunk_target or loop.time() >= deadline:
                        yield bytes(first_chunk)
                        first_chunk.clear()
                else:
                    yield chunk
        except queue.ShutDown:
            return
        finally:
            close_stream()

    response = StreamingHttpResponse(
        stream_zip_async() if use_async_stream else iter_zip_chunks(),
        content_type="application/zip",
    )
    # Django closes responses even when the body iterator was never started.
    getattr(response, "_resource_closers").append(close_stream)
    response.headers["Content-Disposition"] = content_disposition_header(True, f"{root_name}.zip")
    response.headers["Cache-Control"] = f"{_cache_policy(config=config)}, max-age=60, stale-while-revalidate=300"
    response.headers["Last-Modified"] = http_date(mtime)
    response.headers["X-Accel-Buffering"] = "no"
    return _apply_archive_replay_headers(
        response,
        fullpath=fullpath,
        content_type="application/zip",
        is_archive_replay=is_archive_replay,
        config=config,
    )


def favicon_content_type(data: bytes, default: str = "image/x-icon") -> str:
    # The capture retains the .ico filename even for SVG. Browsers need the
    # SVG MIME type both on disk and when the live worker supplies the bytes.
    return "image/svg+xml" if re.search(rb"<svg(?:\s|>)", data[:4096]) else default


def _file_type(name: str) -> tuple[str | None, str | None]:
    # yt-dlp keeps a resumable prefix under the final name plus ".part".
    # Only infer media types, never promote incomplete HTML or scripts.
    if name.lower().endswith(".part"):
        mime, encoding = mimetypes.guess_type(name[:-5])
        if mime and mime.startswith(("video/", "audio/")) and not encoding:
            return mime, None
    return mimetypes.guess_type(name)


def _render_directory_index(
    request,
    path: str,
    fullpath: Path,
    document_root: Path,
    *,
    pinned_directory: Path | None = None,
    static_previews: dict | None = None,
    static_export_root: Path | None = None,
    zip_url: str = "",
    listing: dict | None = None,
) -> HttpResponse:
    from archivebox.core.middleware import admin_login_hint

    try:
        template = loader.select_template(
            [
                "static/directory_index.html",
                "static/directory_index",
            ],
        )
    except TemplateDoesNotExist:
        return static.directory_index(path, fullpath)
    login_hint = False
    if request is not None and static_previews is None:
        if not isinstance(template, DjangoTemplate):
            raise TypeError("Directory previews require a Django template")
        authorize_viewer_scripts(request, template.template.source)
        # Snapshot hosts only receive the one-bit hint. It controls whether
        # ZIP links are crawlable and must never require a Django session.
        login_hint = admin_login_hint(request)
        if login_hint:
            request.archivebox_cache_policy = "private"
        query = request.GET.copy()
        query["download"] = "zip"
        zip_url = f"{quote(request.path, safe='/')}?{query.urlencode()}"
        if listing is not None:
            # Anonymous ZIP buttons add download=zip on click. Preserve the same
            # selection as the listing so the button cannot export unrelated files.
            selection = urlencode([(key, value) for key in ("browse_selection", "browse_path") for value in request.GET.getlist(key)])
            listing.update(zip_url=zip_url, selection=selection, admin_login_hint=login_hint)
            return HttpResponse(template.render(listing))

    entries = []
    visible_entries = []
    # Walk the already validated inode when available. Reopening the archive
    # pathname here would repeat metadata lookups across remote ancestors.
    snapshot = request.__dict__.get("archivebox_snapshot") if request is not None else None
    remote = snapshot is not None and "archive_remote" in settings.STORAGES
    if not remote or fullpath.is_dir():
        with measure_replay_io(request, "directory_scan") as operation:
            if pinned_directory is None and fullpath != document_root:
                fullpath = _resolve_contained_path(document_root, fullpath, request=request, operation=operation)
            if request is not None and _use_replay_open_process(request, operation, fullpath):
                local_entries = request.scope[REPLAY_SCAN_DIRECTORY](fullpath, pinned_directory, operation)
            else:
                local_entries = scan_directory_entries(pinned_directory or fullpath)
            for name, stat_result in local_entries:
                entry_path = fullpath / name
                try:
                    if stat.S_ISLNK(stat_result.st_mode):
                        if isinstance(stat_result, DirectoryEntryStat):
                            resolved, *metadata = stat_result.target
                            _resolve_contained_path(document_root, entry_path, resolved=Path(resolved), request=request)
                            stat_result = DirectoryEntryStat(*metadata)
                        else:
                            resolved = _resolve_contained_path(document_root, entry_path, request=request, operation=operation)
                            stat_result = resolved.stat()
                except (Http404, OSError):
                    continue
                visible_entries.append((entry_path, stat_result))
    if remote:
        from archivebox.storage.replay import directory_entries

        visible_entries.extend(directory_entries(request, snapshot, fullpath, visible_entries))
    visible_entries.sort(key=lambda item: (not stat.S_ISDIR(item[1].st_mode), item[0].name.lower()))
    directory_sizes: dict[str, int] = {}
    snapshot = request.__dict__.get("archivebox_snapshot") if request is not None and request.GET.get("files") else None
    if snapshot is not None:
        directories = {entry.name for entry, result in visible_entries if stat.S_ISDIR(result.st_mode)}
        if directories:
            # File browsing is one directory deep. Use saved sizes rather than
            # recursively opening directories on remote archive storage.
            from archivebox.core.models import ArchiveResult

            results = snapshot.archiveresult_set.filter(output_size__gt=0).only(
                "id",
                "modified_at",
                "plugin",
                "output_files",
                "output_size",
            )
            files, _ = ArchiveResult.recorded_output_sizes(results)
            prefix = path.strip("/")
            prefix = f"{prefix}/" if prefix and prefix != "." else ""
            for file_path, size in files.items():
                if not file_path.startswith(prefix):
                    continue
                child, separator, _ = file_path.removeprefix(prefix).partition("/")
                if separator and child in directories:
                    directory_sizes[child] = directory_sizes.get(child, 0) + size
    from archivebox.plugins.cards import file_preview_url

    for entry, stat_result in visible_entries:
        is_dir = stat.S_ISDIR(stat_result.st_mode)
        directory_size = directory_sizes.get(entry.name) if is_dir else None
        size = "—" if directory_size is None else f"≈{printable_filesize(directory_size)}"
        if not is_dir:
            size = printable_filesize(stat_result.st_size)
        url = str(entry.relative_to(fullpath))
        if is_dir:
            url += "/"

        preview_kind = ""
        mime = _file_type(entry.name)[0] or "application/octet-stream"
        if stat.S_ISREG(stat_result.st_mode) and stat_result.st_size < DIRECTORY_PREVIEW_MAX_BYTES:
            if mime.startswith("image/"):
                preview_kind = "image"
            elif (
                mime.startswith("text/")
                or re.search(r"(?:^|[.+/-])(?:json|xml|javascript|ecmascript|yaml|toml|graphql|sql)(?:[.+/-]|$)", mime)
                or entry.suffix.lower() in CODE_PREVIEW_EXTS
            ):
                preview_kind = "text"
        preview_path = (static_previews or {}).get(entry.relative_to(document_root).as_posix())
        # The file URL selects the previewer. ZIPs navigate like folders and native
        # PDF viewers need the snapshot shell to remove its ancestor sandbox.
        preview = not is_dir and static_previews is None
        preview_url = quote(os.path.relpath(document_root / preview_path, fullpath), safe="/") if preview_path else ""
        if preview:
            preview_url = file_preview_url(path.strip("/"), url)
        raw_url = ""
        # A card's revision must reach the embedded previewer and its original
        # file too, or a recapture can reopen an immutable cached response.
        if preview and request is not None and request.GET.get("browse_focus") == url and (revision := request.GET.get("_abx_rev")):
            suffix = f"&_abx_rev={quote(revision, safe='')}"
            preview_url += suffix
            raw_url = f"{quote(url)}?raw=1{suffix}"
        entries.append(
            {
                "name": url,
                "url": url,
                "preview_kind": preview_kind,
                "preview": preview,
                "inline_preview": (preview and entry.suffix.lower() not in {".zip", ".pdf"})
                or bool(preview_path and preview_path.endswith("-source.html")),
                "preview_url": preview_url,
                "raw_url": raw_url,
                "mimetype": "Directory" if is_dir else mime,
                "size_bytes": (directory_size or 0) if is_dir else stat_result.st_size,
                "is_dir": is_dir,
                "size": size,
                "timestamp": _format_direntry_timestamp(stat_result),
            },
        )

    static_cache_key = ""
    if static_previews is not None:
        directory_query = "index.html"
        snapshot_page_url = quote(os.path.relpath(document_root / "index.html", fullpath), safe="/")
    else:
        from archivebox.core.context_processors import get_static_cache_key

        static_cache_key = get_static_cache_key()
        assert request is not None
        directory_query = "?files=1" if request.GET.get("files") else ""
        path_suffix = f"{path.strip('/')}/" if path.strip("/") else ""
        snapshot_page_url = request.path
        if path_suffix and snapshot_page_url.endswith(path_suffix):
            snapshot_page_url = snapshot_page_url[: -len(path_suffix)]
    # Relative links preserve the browser's encoding of each ancestor, even
    # for literal percent escapes in saved filenames.
    parts = Path(path.strip("/")).parts
    breadcrumbs = []
    for index, name in enumerate(parts):
        depth = len(parts) - index - 1
        href = f"{'../' * depth or './'}{directory_query}"
        if static_previews is not None and depth and not (fullpath.parents[depth - 1] / "index.html").is_file():
            href = ""
        breadcrumbs.append((name, href))
    context = {
        "request": request,
        "directory": f"{path}/",
        "breadcrumbs": breadcrumbs,
        # Only the owning plugin may enrich a grid with saved metadata.
        # Never select templates using a client-supplied query parameter.
        "directory_plugin": path.strip("/").split("/")[0] if snapshot else "",
        "snapshot": snapshot,
        "entries": entries,
        # Opening a captured page from its card should show the document.
        # An explicit Source selection still wins in the file browser.
        "initial_view": "article" if request and request.GET.get("browse_mode") == "preview" else "source",
        "zip_url": zip_url,
        "directory_query": directory_query,
        "parent_url": snapshot_page_url
        if static_previews is not None and not (fullpath.parent / "index.html").is_file()
        else f"../{directory_query}",
        "STATIC_EXPORT": static_export_root is not None,
        "STATIC_EXPORT_ROOT": static_export_root,
        "STATIC_EXPORT_DIR": fullpath,
        "snapshot_page_url": snapshot_page_url,
        "static_export": static_previews is not None,
        "admin_login_hint": login_hint,
        "STATIC_CACHE_KEY": static_cache_key,
    }
    with measure_replay_phase(request, "render"):
        return HttpResponse(template.render(context))


# Ensure common web types are mapped consistently across platforms.
mimetypes.add_type("text/html", ".html")
mimetypes.add_type("text/html", ".htm")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("application/x-ndjson", ".jsonl")
mimetypes.add_type("application/ld+json", ".jsonld")
mimetypes.add_type("text/markdown", ".md")
mimetypes.add_type("text/yaml", ".yml")
mimetypes.add_type("text/yaml", ".yaml")
mimetypes.add_type("text/csv", ".csv")
mimetypes.add_type("text/tab-separated-values", ".tsv")
mimetypes.add_type("application/xml", ".xml")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("video/matroska", ".mkv")
mimetypes.add_type("multipart/related", ".mhtml")
mimetypes.add_type("multipart/related", ".mht")

MARKDOWN_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+(?:\([^)]*\)[^)\s]*)*)\)")
HTML_TAG_RE = re.compile(r"<[A-Za-z][^>]*>")
HTML_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", flags=re.IGNORECASE | re.DOTALL)
HTML_DOCUMENT_RE = re.compile(r"^\s*(?:<!doctype\s+html\b|<html(?:\s|>))", flags=re.IGNORECASE)


def _extract_markdown_candidate(text: str) -> str:
    # Keep the document markers that _looks_like_markdown uses to reject HTML.
    # Stripping its body first both defeated that guard and scanned large saved
    # pages (including embedded assets) for Markdown on every replay request.
    # HTML permits omitted head/body/end tags, including SingleFile's output.
    if HTML_DOCUMENT_RE.match(text):
        return text
    candidate = text
    body_match = HTML_BODY_RE.search(candidate)
    if body_match:
        candidate = body_match.group(1)
    candidate = re.sub(r"^\s*<p[^>]*>", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"</p>\s*$", "", candidate, flags=re.IGNORECASE)
    return candidate.strip()


def _looks_like_markdown(text: str) -> bool:
    if HTML_DOCUMENT_RE.match(text):
        return False
    lower = text.lower()
    if "<html" in lower and "<head" in lower and "</body>" in lower:
        return False
    md_markers = 0
    md_markers += len(re.findall(r"^\s{0,3}#{1,6}\s+\S", text, flags=re.MULTILINE))
    md_markers += len(re.findall(r"^\s*[-*+]\s+\S", text, flags=re.MULTILINE))
    md_markers += len(re.findall(r"^\s*\d+\.\s+\S", text, flags=re.MULTILINE))
    md_markers += text.count("[TOC]")
    md_markers += len(MARKDOWN_INLINE_LINK_RE.findall(text))
    md_markers += text.count("\n---") + text.count("\n***")
    return md_markers >= 6


def _render_text_preview_document(
    text: str,
    title: str,
    *,
    download_url: str = "?raw=1",
    passive_preview: bool = False,
    fetch_source: bool = False,
    saved_images=None,
    original_url="",
    replay_html: str | None = None,
    request=None,
) -> str:
    from archivebox.core.templatetags.core_tags import ui_theme

    escaped_title = html.escape(title)
    escaped_text = html.escape(text)
    suffix = Path(title).suffix.lower()
    plain = suffix == ".txt"
    highlight = loader.render_to_string("static/highlight.html", {"request": request})
    controls = ""
    options = get_file_previewers(title, read_prefix=lambda limit: text[:limit].encode("utf-8")[:limit])
    if "article" in options:
        controls = loader.render_to_string(
            "static/preview_mode.html",
            {
                "standalone": True,
                "fetch_source": fetch_source,
                "previewers": [name for name, provider in options.items() if not provider],
                "markdown": suffix in {".md", ".markdown"},
                "saved_images": saved_images,
                "original_url": original_url,
                "replay_html": replay_html,
            },
        )
        icon = loader.render_to_string("static/download_icon.html")
        controls += f'<a href="{html.escape(download_url)}" download="{escaped_title}" aria-label="Download" style="color:inherit;display:flex">{icon}</a>'
    body = f'<pre class="archivebox-text-preview">\n{escaped_text}</pre>'
    if passive_preview and controls:
        # One-domain replay blocks viewer JS as well as captured scripts.
        # Use normal links and keep the existing replay CSP on both documents.
        rendered = replay_html or (_render_markdown_document(text, request=request) if suffix in {".md", ".markdown"} else text)
        body = f'<iframe class="document-preview" sandbox="" title="{escaped_title}" srcdoc="{html.escape(rendered)}"></iframe>'
    return f"""<!doctype html>
<html lang="en" class="{"plain" if plain else ""}" {ui_theme({"request": request})}>
<head>
{loader.render_to_string("core/typography.html")}
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escaped_title}</title>
    <style>
        html, body {{
            margin: 0;
            padding: 0;
            background: var(--paper);
            color: var(--ink);
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
        }}
        html.plain, .plain body, .plain .archivebox-text-preview, .plain .archivebox-text-preview-header {{
            background: var(--paper);
            color: light-dark(black, var(--ink));
        }}
        .archivebox-text-preview-header {{
            display: flex;
            align-items: center;
            gap: 12px;
            overflow-wrap: anywhere;
            position: sticky;
            top: 0;
            z-index: 1;
            padding: 10px 14px;
            font-family: var(--font-family-primary);
            font-size: 12px;
            line-height: 1.4;
            color: var(--muted);
            background: var(--base);
            border-bottom: 1px solid var(--line);
            backdrop-filter: blur(8px);
        }}
        .archivebox-text-preview {{
            margin: 0;
            padding: 14px;
            white-space: pre-wrap;
            word-break: break-word;
            tab-size: 2;
            line-height: 1.45;
            font-size: 13px;
        }}
    </style>
</head>
<body>
    <div class="archivebox-text-preview-header"><span style="flex:1;min-width:0">{escaped_title}</span>{controls}</div>
    {body}
{highlight}
{loader.render_to_string("includes/preview_height.html")}
</body>
</html>"""


def _render_image_preview_document(image_url: str, title: str, *, request=None) -> str:
    from archivebox.core.templatetags.core_tags import ui_theme

    escaped_title = html.escape(title)
    escaped_url = html.escape(image_url, quote=True)
    return f"""<!doctype html>
<html lang="en" {ui_theme({"request": request})}>
<head>
{loader.render_to_string("core/typography.html")}
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escaped_title}</title>
    <style>
        html, body {{
            margin: 0;
            padding: 0;
            width: 100%;
            background: var(--paper);
        }}
        body {{
            overflow: visible;
        }}
        .archivebox-image-preview {{
            width: 100%;
            min-width: 100%;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: flex-start;
            box-sizing: border-box;
        }}
        .archivebox-image-preview img {{
            display: block;
            width: auto;
            max-width: 100%;
            height: auto;
            margin: 0 auto;
        }}
    </style>
</head>
<body>
    <div class="archivebox-image-preview">
        <img src="{escaped_url}" alt="{escaped_title}">
    </div>
{loader.render_to_string("includes/preview_height.html")}
</body>
</html>"""


def rewrite_navigation_links(
    html_text: str,
    page_url: str,
    links: dict[str, str],
    *,
    asset_base: str | None = None,
    external_links_script: str | None = None,
) -> tuple[str, int]:
    """Rewrite a served/exported representation; callers keep captured bytes intact.

    Keys use the existing original-domain replay identity: //host/path?query.
    Unknown destinations remain live, and fragments never affect capture lookup.
    """
    parsed = Resources(html_text, navigation=True)
    parsed.feed(html_text)
    if not parsed.get_starttag_text():
        return html_text, 0
    original_base = urljoin(page_url, parsed.base_href or "")
    replacements = [(start, end, "") for start, end in parsed.base_tags] if asset_base is not None else []
    for start, end, href in parsed.spans:
        if not href or href.startswith("#"):
            continue
        absolute = urlsplit(urljoin(original_base, href))
        if absolute.scheme not in {"http", "https"}:
            continue
        key = absolute._replace(scheme="", fragment="").geturl()
        target = links.get(key, absolute._replace(fragment="").geturl())
        if absolute.fragment:
            target += f"#{absolute.fragment}"
        replacements.append((start, end, html.escape(target, quote=True)))
    # Like pywb's server/client split, initial anchors work without JS while an
    # observer covers links inserted by the saved site's scripts. Unlike full
    # Wombat virtualization this intentionally leaves fetch/XHR/forms untouched.
    config = (
        json.dumps({"base": original_base, "links": {} if external_links_script else links, "external": bool(external_links_script)})
        .replace("<", "\\u003c")
        .replace("&", "\\u0026")
    )
    injected = f'<base href="{html.escape(asset_base, quote=True)}">' if asset_base is not None else ""
    if external_links_script:
        injected += f'<script src="{html.escape(external_links_script, quote=True)}"></script>'
    injected += (
        "<script data-archivebox-original-replay>(()=>{const abxReplay="
        + config
        + ";"
        + r"""
  const exported = abxReplay.external && globalThis.__archiveboxExport;
  if (exported) abxReplay.links = exported.links;
  const linkBase = exported ? exported.base : location.href;
  const destinations = new Set(Object.values(abxReplay.links).map(value => new URL(value, linkBase).href));
  const map = a => {
    const raw = a.getAttribute('href');
    if (!raw || raw.startsWith('#')) return;
    let local, url;
    try { local = new URL(raw, location.href); url = new URL(raw, abxReplay.base); } catch { return; }
    local.hash = '';
    if (destinations.has(local.href) || !['http:', 'https:'].includes(url.protocol)) return;
    const key = '//' + url.host + url.pathname + url.search;
    const destination = abxReplay.links[key];
    const target = destination ? new URL(destination, linkBase).href + url.hash : url.href;
    if (raw !== target) a.setAttribute('href', target);
  };
  const scan = node => { if (node.nodeType !== 1) return; if (node.matches('a[href],area[href]')) map(node); node.querySelectorAll('a[href],area[href]').forEach(map); };
  new MutationObserver(changes => changes.forEach(change => {
    if (change.type === 'attributes') map(change.target);
    else change.addedNodes.forEach(scan);
  })).observe(document.documentElement, {subtree:true, childList:true, attributes:true, attributeFilter:['href']});
  document.addEventListener('click', event => { const link = event.target.closest?.('a[href],area[href]'); if (link) map(link); }, true);
})();</script>"""
    )
    insertion = parsed.head_end or parsed.doctype_end
    replacements.append((insertion, insertion, injected))
    # Copy each untouched span once. Rebuilding a multi-MB SingleFile document
    # for every anchor makes replay cost grow with bytes times link count.
    chunks = []
    previous = 0
    for start, end, replacement in sorted(replacements):
        chunks.extend((html_text[previous:start], replacement))
        previous = end
    chunks.append(html_text[previous:])
    return "".join(chunks), len(replacements)


def _rewrite_original_domain_links(request, html_text: str, rel_path: str) -> tuple[str, int]:
    """Apply native replay navigation to original-domain and configured web views."""
    from archivebox.core.models import Snapshot
    from archivebox.core.permissions import public_snapshots_queryset
    from archivebox.core.routes_util import build_original_url

    domain = request.__dict__.get("archivebox_original_domain")
    snapshot = request.__dict__.get("archivebox_snapshot")
    config = request.__dict__.get("archivebox_config") or get_config()
    if snapshot is None or (not domain and not config.REWRITE_ARCHIVED_LINKS):
        return html_text, 0
    parsed = Resources(html_text, navigation=True)
    parsed.feed(html_text)
    original_base = urljoin(snapshot.url, parsed.base_href or "")
    links = {}
    if config.REWRITE_ARCHIVED_LINKS:
        # Bound the lookup and injected map to this document's destinations, not
        # the entire archive. Dynamic copies of those links share the same map.
        candidates = set()
        for _start, _end, href in parsed.spans:
            parts = urlsplit(urljoin(original_base, href))
            if parts.scheme in {"http", "https"} and parts.hostname:
                candidates.update(parts._replace(scheme=scheme, fragment="").geturl() for scheme in ("http", "https"))
        # Archived scripts must not receive private or unlisted URLs, even when
        # an administrator is viewing the page.
        urls = (
            public_snapshots_queryset(Snapshot.objects.filter(url__in=candidates))
            .filter(output_size__gt=0)
            .values_list("url", flat=True)
            .distinct()
        )
        for url in urls:
            parts = urlsplit(url)
            if parts.scheme in {"http", "https"} and parts.hostname:
                links[parts._replace(scheme="", fragment="").geturl()] = build_original_url(
                    parts.hostname,
                    (parts.path or "/") + (f"?{parts.query}" if parts.query else ""),
                    request=request,
                )
    links.update(request.__dict__.get("archivebox_original_links", {}))
    if not domain:
        return rewrite_navigation_links(html_text, snapshot.url, links)
    asset_base = build_original_url(domain, f"_archivebox/files/{snapshot.id}/{posixpath.dirname(rel_path)}/", request=request)
    replacements = []
    resources = Resources(html_text)
    resources.feed(html_text)
    for start, end, resource in resources.spans:
        if not resource or urlsplit(resource).scheme in {"data", "blob", "javascript"}:
            continue
        if resource.startswith(("/", "http://", "https://", "//")):
            continue
        parts = urlsplit(resource)
        local = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), parts.path))
        if not local.startswith("../") and (snapshot.output_dir / local).is_file():
            target = build_original_url(domain, f"_archivebox/files/{snapshot.id}/{local}", request=request)
            query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "raw"])
            target += (f"?{query}" if query else "") + (f"#{parts.fragment}" if parts.fragment else "")
        else:
            target = urljoin(original_base, resource)
        replacements.append((start, end, html.escape(target, quote=True)))
    chunks = []
    previous = 0
    for start, end, replacement in sorted(replacements):
        chunks.extend((html_text[previous:start], replacement))
        previous = end
    chunks.append(html_text[previous:])
    return rewrite_navigation_links("".join(chunks), snapshot.url, links, asset_base=asset_base)


class _PassiveThumbnailResources(Resources):
    def handle_starttag(self, tag, attrs):
        # A passive thumbnail needs only script fetches, not the asset spans
        # collected by the ordinary replay parser.
        if tag in {"script", "link"}:
            super().handle_starttag(tag, attrs)

    handle_startendtag = handle_starttag


def _passive_html_thumbnail(html_text: str) -> str:
    """Omit unusable script fetches from a scriptless card, not full replay."""
    resources = _PassiveThumbnailResources(html_text, passive=True)
    resources.feed(html_text)
    chunks = []
    previous = 0
    for start, end, replacement in resources.script_tags:
        chunks.extend((html_text[previous:start], replacement))
        previous = end
    chunks.append(html_text[previous:])
    return "".join(chunks)


def _rewrite_document_for_request(
    request,
    html_text: str,
    document_root: Path | None,
    html_rel_path: str,
    source_html: str | None = None,
) -> tuple[str, int]:
    if not document_root:
        return html_text, 0
    try:
        with measure_replay_io(request, "document_transform", storage=False):
            return rewrite_saved_document(
                html_text,
                snapshot_root=document_root,
                rel_path=html_rel_path,
                content_type="text/html",
                page_url=request.__dict__.get("archivebox_snapshot_url"),
                document_url=request.build_absolute_uri(),
                source_text=source_html,
            )
    except (OSError, ValueError, TypeError, RecursionError):
        # Saved plugin artifacts are optional and may be incomplete, malformed,
        # or removed concurrently. Image enrichment must not break file replay.
        return html_text, 0


def _apply_transformed_html_preview_style(html_text: str) -> str:
    if "archivebox-static-html-preview-style" in html_text:
        return html_text
    if re.search(r"</head\s*>", html_text, flags=re.IGNORECASE):
        return re.sub(r"</head\s*>", f"{TRANSFORMED_HTML_PREVIEW_STYLE}\\g<0>", html_text, count=1, flags=re.IGNORECASE)
    return f"{TRANSFORMED_HTML_PREVIEW_STYLE}\n{html_text}"


def _set_transformed_response_headers(
    response,
    fullpath: Path,
    statobj: os.stat_result,
    encoding: str | None,
    cache_policy: str,
) -> None:
    response.headers["Last-Modified"] = http_date(statobj.st_mtime)
    response.headers["Cache-Control"] = f"{cache_policy}, max-age=60, stale-while-revalidate=300"
    response.headers["Content-Disposition"] = cast(str, content_disposition_header(False, fullpath.name))
    if encoding:
        response.headers["Content-Encoding"] = encoding


def _render_markdown_document(markdown_text: str, *, request=None) -> str:
    from archivebox.core.templatetags.core_tags import ui_theme

    # Saved repository READMEs need the same table/code rendering in every install;
    # an optional dependency silently degraded them to a partial handwritten parser.
    body = markdown(markdown_text, extensions=["extra", "toc", "sane_lists"], output_format="html")
    theme = ui_theme({"request": request})
    wrapped = (
        f'<!doctype html><html {theme}><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<style>body{max-width:900px;margin:24px auto;padding:0 16px;"
        "font-family:var(--font-family-primary);"
        "line-height:1.55;} img{max-width:100%;}"
        ".toc ul{list-style:none;padding-left:0;} .toc li{margin:4px 0;}"
        + loader.render_to_string("static/markdown.css.html")
        + "</style>"
        + loader.render_to_string("core/typography.html")
        + "</head><body>"
        + f"{body}"
        "</body></html>"
    )
    return wrapped


def _content_type_base(content_type: str) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def authorize_viewer_scripts(request, source):
    """Authorize only handlers from the installed, unrendered template source."""
    from base64 import b64encode
    from secrets import token_urlsafe

    if not getattr(request, "archivebox_viewer_nonce", None):
        request.archivebox_viewer_nonce = token_urlsafe(24)
        request.archivebox_viewer_handlers = set()
    # Image fallbacks and ZIP downloads use literal handlers. CSP can permit
    # that exact handler without permitting arbitrary inline event handlers.
    request.archivebox_viewer_handlers.update(
        b64encode(hashlib.sha256(html.unescape(handler).encode()).digest()).decode()
        for handler in re.findall(r'\s(?:onerror|onclick)="([^"]+)"', source)
        if "{{" not in handler and "{%" not in handler
    )


def _apply_archive_replay_headers[Response: HttpResponse | StreamingHttpResponse](
    response: Response,
    *,
    fullpath: Path,
    content_type: str,
    is_archive_replay: bool,
    request=None,
    config=None,
    display_path: Path | None = None,
    trusted_viewer=False,
    **config_kwargs,
) -> Response:
    if request is not None and request.GET.get("preview"):
        # A browser must not satisfy a raw Range read from cached preview HTML.
        patch_vary_headers(response, ("Range",))
    if not is_archive_replay:
        return response

    config = config or get_config(resolve_plugins=False, **config_kwargs)
    original_url = getattr(request, "archivebox_snapshot_url", "")
    if (
        original_url
        and isinstance(response, HttpResponse)
        and not response.streaming
        and response.get("Content-Type", "").startswith("text/html")
        and response.content
    ):
        response.content = add_document_metadata(
            response.content.decode(response.charset),
            original_url,
            scriptless=config.SHOULD_NEUTER_RISKY_REPLAY and not trusted_viewer,
        )
        if "Content-Length" in response:
            response["Content-Length"] = str(len(response.content))
    response.headers["X-Robots-Tag"] = "noindex, follow"
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-ArchiveBox-Security-Mode", config.SERVER_SECURITY_MODE)
    if not config.SHOULD_NEUTER_RISKY_REPLAY:
        return response

    if trusted_viewer:
        # Only the installed file browser and viewer templates below
        # opt in. Their saved inputs always make separate requests and
        # must never inherit the viewer's script policy.
        from archivebox.core.views import _trusted_snapshot_frame_csp

        assert request is not None
        response.headers["Content-Security-Policy"] = _trusted_snapshot_frame_csp(request)
        response.headers["Referrer-Policy"] = "no-referrer"
    # A tab, embedded preview and byte range can share a URL, but
    # must never reuse each other's cached representation.
    if (display_path or fullpath).suffix.lower() in {".html", ".htm", ".xhtml"}:
        patch_vary_headers(response, ("Range", "Sec-Fetch-Dest"))
    mime = _content_type_base(content_type)
    if mime.endswith(("javascript", "ecmascript")):
        # A script subresource runs under its caller's policy. Keep saved
        # source readable but never supply an executable MIME type to a
        # plugin previewer or worker. Installed static assets use a separate route.
        response.headers["Content-Type"] = "text/plain; charset=utf-8"
    if mime == "application/pdf":
        # The native viewer requires dropping the sandbox. On a shared
        # origin keep the same sandbox as other documents, even for ranges.
        response.headers["Content-Disposition"] = content_disposition_header(True, (display_path or fullpath).name)
        patch_vary_headers(response, ("Range", "Sec-Fetch-Dest"))

    # The browser can receive partial or mislabeled outputs. Use the same
    # policy even when no bytes are available to inspect (HEAD, 304, Range).
    # Preserve native playback of nosniff media and strict JSON. Never
    # exempt arbitrary image/*, which includes SVG documents.
    passive = mime in {"application/json", "image/png", "image/jpeg", "image/gif", "image/webp", "image/avif"} or mime.startswith(
        ("video/", "audio/"),
    )
    if "Content-Security-Policy" not in response.headers and not passive:
        from archivebox.core.routes_util import get_public_viewer_origins, get_snapshot_base_url

        # On a shared origin 'self' includes admin and every other snapshot.
        # A trailing slash makes the source match descendants of this one.
        snapshot = getattr(request, "archivebox_snapshot", None)
        root = get_snapshot_base_url(str(snapshot.id), request=request, config=config).rstrip("/") + "/" if snapshot else ""
        frames = root or "'none'"
        viewer_origins = " ".join(get_public_viewer_origins(config=config))
        response.headers["Content-Security-Policy"] = (
            "sandbox; "
            "default-src 'none'; "
            f"frame-src {frames}; "
            "script-src 'none'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "form-action 'none'; "
            "connect-src 'none'; "
            "worker-src 'none'; "
            f"frame-ancestors 'self' {viewer_origins}; "
            f"style-src {root} 'unsafe-inline' data: blob:; "
            f"img-src {root} data: blob:; "
            f"media-src {root} data: blob:; "
            f"font-src {root} data: blob:;"
        )
        response.headers.setdefault("Referrer-Policy", "no-referrer")

    return response


def screenshot_thumbnail(request, path, document_root):
    """Best-effort preview of an authorized screenshot, with the original as fallback."""
    from io import BytesIO

    from django.core.cache import caches

    if Path(path).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None
    try:
        # Recheck the saved file even on a hit. Use the same pinned inode and
        # containment checks as replay, including for legacy archive layouts.
        with _open_archive_path(document_root, path, request=request) as (_, _, _, pinned, info):
            # Only a local stat has the inode identity required by the cache.
            if pinned is None or not isinstance(info, os.stat_result):
                return None
            if not stat.S_ISREG(info.st_mode) or not 8192 < info.st_size <= 8 * 1024 * 1024:
                return None
            key = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
            try:
                data = caches["thumbnails"].get(key)
            except Exception:
                data = None
            if data is None:
                from PIL import Image

                with pinned.open("rb") as source, Image.open(source, formats=("PNG", "JPEG", "WEBP")) as image:
                    # Only the top of a tall page is visible with object-fit:
                    # cover. Bound decoded pixels before loading or cropping.
                    if image.width <= 400 or image.width * image.height > 8_000_000:
                        return None
                    # Resize from the visible box directly. A separate crop
                    # copies a full-width square for every portrait screenshot.
                    if image.height > image.width:
                        top = image.resize((400, 400), Image.Resampling.BILINEAR, box=(0, 0, image.width, image.width), reducing_gap=2)
                    else:
                        image.thumbnail((400, 400), Image.Resampling.BILINEAR)
                        top = image
                    output = BytesIO()
                    top.convert("RGB").save(output, "JPEG", quality=82)
                    data = output.getvalue()
                if len(data) >= info.st_size:
                    return None
                try:
                    caches["thumbnails"].set(key, data, timeout=3600)
                except Exception:
                    pass
    except Exception:
        # Corrupt, oversized, unsupported or disappearing captures still
        # follow the normal image endpoint and browser fallback chain.
        return None
    response = HttpResponse(data, content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=604800, immutable"
    return response


def serve_static_with_byterange_support(
    request,
    path,
    document_root=None,
    show_indexes=False,
    is_archive_replay=False,
    check_modified_since=True,
):
    """Open replay output once; derive metadata and stream from that same inode."""
    assert document_root
    # Admin image previews also read snapshot storage. A new caller with an
    # authorized snapshot must inherit the same policy as the replay routes.
    is_archive_replay = is_archive_replay or request.__dict__.get("archivebox_snapshot") is not None
    source = None
    response = None

    def open_source():
        nonlocal source
        if request.method == "HEAD":
            return None
        if source is None:
            # Delay payload I/O until the representation actually needs bytes:
            # HEAD, 304, and viewer wrappers only need the pinned metadata.
            with measure_replay_io(request, "source_open"):
                if getattr(statobj, "superseded", False):
                    from archivebox.storage.replay import RemoteFileReader

                    # Document renderers need a seekable source. A restore
                    # would return the very same superseded local file.
                    source = RemoteFileReader(fullpath).open_file()
                elif pinned is None:
                    from archivebox.storage.backends import archive_storage

                    storage = archive_storage()
                    storage.restore(fullpath.relative_to(storage.location).as_posix(), authorize=_authorize_shared_file(request))
                    # Pin the actual materialized inode under the same containment
                    # checks as a local request, including aliases and symlinks.
                    with _open_archive_path(document_root, path, case_sensitive=True, request=request) as (_, _, _, local, _):
                        if local is None:
                            raise FileNotFoundError(path)
                        source = local.open("rb")
                else:
                    source = pinned.open("rb")
        source.seek(0)
        return source

    try:
        with _open_archive_path(
            document_root,
            path,
            case_sensitive=bool(request.__dict__.get("archivebox_crawler_raw")),
            request=request,
        ) as (
            fullpath,
            path,
            root,
            pinned,
            statobj,
        ):
            with measure_replay_io(request if is_archive_replay else None, "prepare_output", storage=False):
                response = _serve_static_response(
                    request,
                    path,
                    document_root,
                    show_indexes,
                    is_archive_replay,
                    check_modified_since,
                    fullpath=fullpath,
                    canonical_root=root,
                    pinned=pinned,
                    statobj=statobj,
                    open_source=open_source,
                )
            return response
    except (FileNotFoundError, NotADirectoryError, PermissionError, SuspiciousFileOperation) as error:
        raise Http404("Archive output is unavailable") from error
    except OSError as error:
        from archivebox.storage.backends import UploadPending

        if isinstance(error, UploadPending):
            return HttpResponse(status=503, headers={"Retry-After": "2", "Cache-Control": "no-store"})
        # Some mounts reject a literal filename before we can try its URL
        # spelling. A failed read of an already opened file is still an error.
        if error.errno in (errno.ELOOP, errno.ENAMETOOLONG) or (error.errno == errno.EINVAL and error.filename and source is None):
            raise Http404("Archive output is unavailable") from error
        raise
    finally:
        if source is not None:
            if response is not None and response.streaming:
                response._resource_closers.append(source.close)
            else:
                source.close()


def _serve_static_response(
    request,
    path,
    document_root,
    show_indexes,
    is_archive_replay,
    check_modified_since,
    *,
    fullpath,
    canonical_root,
    pinned,
    statobj,
    open_source,
):
    """
    Overrides Django's built-in django.views.static.serve function to support byte range requests.
    This allows you to do things like seek into the middle of a huge mp4 or WACZ without downloading the whole file.
    https://github.com/satchamo/django/commit/2ce75c5c4bee2a858c0214d136bfcd351fcde11d
    """
    assert document_root

    def read_source(size: int = -1) -> bytes:
        source = open_source()
        if source is None:
            return b""
        # A buffered document read can wait for the remote object before
        # there are any headers, even when opening its inode was fast.
        with measure_replay_io(request, "source_read"):
            return source.read(size)

    config = request.__dict__.get("archivebox_config")
    if config is None:
        config = get_config(resolve_plugins=False)
    cache_policy = getattr(request, "archivebox_cache_policy", None) or _cache_policy(config=config)
    if statobj is not None and stat.S_ISDIR(statobj.st_mode):
        if show_indexes:
            # A saved card is a subset of the snapshot. Resolve its manifest
            # for downloads too, before walking the tree or restoring remote files.
            listing = None
            if (
                not path.strip("/")
                and request.GET.get("files")
                and (request.GET.get("browse_selection") or request.GET.getlist("browse_path"))
                and (owner := getattr(request, "archivebox_snapshot", None))
            ):
                from archivebox.plugins.cards import file_card_context

                listing = file_card_context(owner, request.GET.get("browse_selection"), request, _load_file_inventory(canonical_root) or {})
            if request.GET.get("download") == "zip":
                response = _build_directory_zip_response(
                    fullpath,
                    path,
                    included={entry["name"] for entry in listing["entries"]} if listing is not None else None,
                    remote="archive_remote" in settings.STORAGES and bool(request.__dict__.get("archivebox_snapshot")),
                    is_archive_replay=is_archive_replay,
                    use_async_stream=_is_asgi_request(request),
                    head_only=request.method == "HEAD",
                    mtime=statobj.st_mtime,
                    config=config,
                )
                response.headers["Cache-Control"] = f"{cache_policy}, max-age=60, stale-while-revalidate=300"
                return response
            response = _render_directory_index(
                request,
                path,
                fullpath,
                canonical_root,
                listing=listing,
                pinned_directory=pinned if pinned != fullpath and fullpath.is_relative_to(canonical_root) else None,
            )
            cache_policy = getattr(request, "archivebox_cache_policy", None) or cache_policy
            response.headers["Cache-Control"] = f"{cache_policy}, max-age=60, stale-while-revalidate=300"
            response.headers["Last-Modified"] = http_date(statobj.st_mtime)
            return _apply_archive_replay_headers(
                response,
                trusted_viewer=True,
                fullpath=fullpath,
                content_type="text/html",
                is_archive_replay=is_archive_replay,
                request=request,
                config=config,
            )
        raise Http404(_("Directory indexes are not allowed here."))
    if statobj is None:
        raise Http404(_("“%(path)s” does not exist") % {"path": fullpath})

    display_path = canonical_root / path if not fullpath.is_relative_to(canonical_root) else fullpath
    # Captured site icons are intentionally shareable even for private snapshots.
    # Only raw icon responses qualify, not generated previews or directory pages.
    favicon_cache_control = (
        FAVICON_CACHE_CONTROL
        if display_path.stem.lower() == "favicon"
        and display_path.suffix.lower() in {".ico", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}
        and not request.GET.get("preview")
        else None
    )
    document_root = Path(document_root) if document_root else None
    rel_path = path
    # Available captured assets can change without changing the CSS source.
    # Raw/ranges keep stored bytes; HEAD must not fetch a cold payload.
    content_type, encoding = _file_type(display_path.name)
    if request.GET.get("preview") == "options" and not request.META.get("HTTP_RANGE"):
        matches = get_file_previewers(
            rel_path,
            getattr(request, "archivebox_file_mimetype", None) or content_type or "",
            read_prefix=read_source,
        )
        from archivebox.plugins.output_groups import display_plugin_name

        # A plugin's own viewer uses its declared spelling. Other formats
        # offered by the same plugin keep their individual labels.
        options = [
            {
                "name": name,
                "label": display_plugin_name(name) if provider and provider[0] == name else name.replace("_", " ").title(),
                "plugin": bool(provider),
            }
            for name, provider in matches.items()
        ]
        return JsonResponse(options, safe=False, headers={"Cache-Control": "private, no-store"})
    if (
        is_archive_replay
        and config.SHOULD_NEUTER_RISKY_REPLAY
        and content_type == "application/pdf"
        and not request.GET.get("raw")
        and not request.META.get("HTTP_RANGE")
        and (request.headers.get("Sec-Fetch-Dest") == "iframe" or request.GET.get("preview"))
    ):
        # A preview must not start an automatic download. Return a fixed
        # document without opening the PDF or running any viewer scripts.
        response = HttpResponse(
            '<!doctype html><meta charset="utf-8"><title>PDF</title>'
            '<body style="display:grid;place-items:center;height:100vh;margin:0;font:500 15px system-ui;color-scheme:light dark">'
            '<a href="?raw=1&amp;download=1" download style="display:flex;align-items:center;gap:8px;'
            'padding:10px 16px;border-radius:8px;background:#831e42;color:white;text-decoration:none">'
            + loader.render_to_string("static/download_icon.html")
            + "Download PDF</a></body>",
        )
        # Only this fixed, scriptless link retains its origin so a private
        # download sends the reader's SameSite cookie. PDF bytes never do.
        response["Content-Security-Policy"] = (
            "sandbox allow-downloads allow-same-origin; default-src 'none'; style-src 'unsafe-inline'; "
            "script-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
        )
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        patch_vary_headers(response, ("Range", "Sec-Fetch-Dest"))
        return _apply_archive_replay_headers(
            response,
            fullpath=fullpath,
            display_path=display_path,
            content_type="text/html",
            is_archive_replay=True,
            config=config,
        )
    if encoding and request.GET.get("raw") and not request.GET.get("preview"):
        # A compressed archive is itself the requested file. Content-Encoding
        # would decompress it in the browser and invalidate digests and ranges.
        content_type = "application/gzip" if encoding == "gzip" else "application/octet-stream"
        encoding = None
    enrich_document = bool(
        document_root
        and content_type != "text/html"
        and get_document_hooks(rel_path, content_type or "application/octet-stream")
        and not request.GET.get("raw")
        and not request.META.get("HTTP_RANGE")
        and statobj.st_size <= 10 * 1024 * 1024,
    )
    etag = None
    if document_root and not enrich_document:
        revision = request.__dict__.get("archivebox_output_revision")
        # Live requests already resolved the completed hash generation in DB.
        # Keep the on-disk inventory for standalone/static callers only.
        file_hash = (
            (hashlib.sha256(f"{revision}:{rel_path}".encode()).hexdigest() if revision else None)
            if revision is not None
            else _hash_for_path(document_root, rel_path)
        )
        if file_hash:
            etag = f'"{file_hash}"'

    if (
        is_archive_replay
        and request.method == "GET"
        and request.GET.get("thumbnail") == "1"
        and not request.GET.get("raw")
        and not request.GET.get("download")
        and not request.GET.get("preview")
        and "HTTP_RANGE" not in request.META
        and content_type in {"image/png", "image/jpeg", "image/webp"}
    ):
        # Public cards use the same inode-checked JPEG cache as admin.
        # On a cold web node only materialize what an ordinary complete
        # read would cache. Range and download requests keep their bytes.
        if pinned is None and 8192 < statobj.st_size <= min(settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES, 8 * 1024 * 1024):
            open_source()
        if response := screenshot_thumbnail(request, path, document_root):
            return _apply_archive_replay_headers(
                response,
                fullpath=fullpath,
                display_path=display_path,
                content_type="image/jpeg",
                is_archive_replay=True,
                request=request,
                config=config,
            )

    # A preview is generated by current application/plugin code. Its source
    # archive can stay unchanged across deployments that fix the viewer, so
    # neither the source hash nor mtime can validate the generated response.
    if etag and not request.GET.get("preview"):
        inm = request.META.get("HTTP_IF_NONE_MATCH")
        if inm:
            inm_list = [item.strip() for item in inm.split(",")]
            if etag in inm_list or etag.strip('"') in [i.strip('"') for i in inm_list]:
                not_modified = HttpResponseNotModified()
                not_modified.headers["ETag"] = etag
                not_modified.headers["Cache-Control"] = favicon_cache_control or f"{cache_policy}, max-age=31536000, immutable"
                not_modified.headers["Last-Modified"] = http_date(statobj.st_mtime)
                return _apply_archive_replay_headers(
                    not_modified,
                    fullpath=fullpath,
                    display_path=display_path,
                    content_type=content_type or "",
                    is_archive_replay=is_archive_replay,
                    request=request,
                    config=config,
                )

    if display_path.suffix.lower() == ".ico":
        content_type = favicon_content_type(read_source(4096), content_type or "image/x-icon")
    # yt-dlp description sidecars have no standard mimetypes mapping; serving
    # them as octet-stream makes browsers download instead of displaying text.
    preserve_plain_text = display_path.suffix.lower() in {".log", ".sh", ".jsonl", ".description"}
    # Fetch metadata selects the display only. Every plugin's saved HTML
    # still gets the response sandbox, even for imported or unlisted files.
    # Plain HTTP browsers may omit the header on explicit preview requests.
    destination = request.headers.get("Sec-Fetch-Dest")
    # A URL-shaped image name often loses the suffix of the saved body.
    # Browsers cannot display an octet-stream SVG. Only identify embedded
    # images here. Opening a document must retain the normal sandbox policy.
    if destination == "image" and content_type in (None, "application/octet-stream") and not encoding:
        if getattr(statobj, "mimetype", "") == "image/svg+xml":
            content_type = "image/svg+xml"
        elif pinned is not None and request.method == "GET" and not request.META.get("HTTP_RANGE"):
            content_type = favicon_content_type(read_source(4096), content_type or "")
    thumbnail = request.GET.get("preview") == "thumbnail"
    embedded = destination == "iframe" or (not destination and (thumbnail or request.GET.get("preview") == "1"))
    source_only = (
        is_archive_replay
        and config.SHOULD_NEUTER_RISKY_REPLAY
        and content_type in {"text/html", "application/xhtml+xml"}
        # A generated thumbnail ignores Range. Its raw file supports Range.
        and (not embedded or bool(request.GET.get("raw")) or (not thumbnail and bool(request.META.get("HTTP_RANGE"))))
    )
    preserve_plain_text = preserve_plain_text or source_only
    if preserve_plain_text:
        content_type = "text/plain"
    content_type = content_type or "application/octet-stream"
    # Add charset for text-like types (best guess), but don't override the type.
    is_text_like = content_type.startswith("text/") or content_type in {
        "application/json",
        "application/javascript",
        "application/xml",
        "application/x-ndjson",
        "image/svg+xml",
    }
    if is_text_like and "charset=" not in content_type:
        content_type = f"{content_type}; charset=utf-8"
    view = request.GET.get("previewer")
    preview_provider = None
    if request.GET.get("preview") and not thumbnail and not request.META.get("HTTP_RANGE"):
        match = get_file_previewer(rel_path, content_type, root=canonical_root, view=view)
        if match and not match[1]:
            preview_provider = match[0]
    # Original-domain resources and raw downloads retain the exact bytes.
    # Only the snapshot UI needs the escaped source previewer and its controls.
    show_source = source_only and not request.GET.get("raw") and not getattr(request, "archivebox_original_domain", "")
    preview_as_text_html = (
        (bool(request.GET.get("preview")) or show_source)
        and not thumbnail
        and (is_text_like or display_path.suffix.lower() in CODE_PREVIEW_EXTS)
        and (bool(request.GET.get("raw")) or not content_type.startswith("text/html"))
        and not content_type.startswith("image/svg+xml")
    )
    if request.GET.get("preview") and not thumbnail and view == "source":
        preview_as_text_html = True
    preview_as_image_html = (
        bool(request.GET.get("preview")) and not thumbnail and content_type.startswith("image/") and not preview_as_text_html
    )
    # If-None-Match takes precedence. A replacement can share the old file's
    # second-resolution mtime even though its result and ETag have changed.
    if (
        check_modified_since
        and not request.META.get("HTTP_IF_NONE_MATCH")
        and not request.GET.get("preview")
        and not enrich_document
        and not content_type.startswith(("text/plain", "text/html"))
        and not static.was_modified_since(
            request.META.get("HTTP_IF_MODIFIED_SINCE"),
            statobj.st_mtime,
        )
    ):
        not_modified = HttpResponseNotModified()
        not_modified.headers["Cache-Control"] = favicon_cache_control or f"{cache_policy}, max-age=60, stale-while-revalidate=300"
        return _apply_archive_replay_headers(
            not_modified,
            fullpath=fullpath,
            display_path=display_path,
            content_type=content_type,
            is_archive_replay=is_archive_replay,
            request=request,
            config=config,
        )

    if preview_provider and request.GET.get("preview") and not thumbnail and not request.META.get("HTTP_RANGE"):
        raw_query = request.GET.copy()
        raw_query.pop("preview", None)
        raw_query["raw"] = "1"
        document = render_plugin_file_preview(
            preview_provider,
            display_path.name,
            f"{quote(request.path, safe='/')}?{raw_query.urlencode()}",
            static_base=urljoin(request.path, posixpath.relpath("_static", posixpath.dirname(rel_path) or ".") + "/"),
        )
        response = HttpResponse(document, content_type="text/html; charset=utf-8")
        _set_transformed_response_headers(response, display_path, statobj, None, cache_policy)
        return _apply_archive_replay_headers(
            response,
            trusted_viewer=True,
            fullpath=fullpath,
            display_path=display_path,
            content_type="text/html",
            is_archive_replay=is_archive_replay,
            request=request,
            config=config,
        )

    # A shared archive explorer for ZIP outputs from any plugin. Raw/range
    # requests retain the original bytes for downloads and seekable reads.
    if (
        not preview_as_text_html
        and display_path.suffix.lower() == ".zip"
        and request.GET.get("preview")
        and not thumbnail
        and not request.META.get("HTTP_RANGE")
    ):
        raw_query = request.GET.copy()
        raw_query.pop("preview", None)
        raw_query["raw"] = "1"
        viewer = loader.get_template("static/directory_index.html")
        if is_archive_replay and config.SHOULD_NEUTER_RISKY_REPLAY:
            authorize_viewer_scripts(request, getattr(viewer, "template").source)
        wrapped = viewer.render(
            {
                "request": request,
                "title": display_path.name,
                "output_path": f"{request.path}?{raw_query.urlencode()}",
                "archive_size": statobj.st_size,
            },
        )
        response = HttpResponse(wrapped, content_type="text/html; charset=utf-8")
        _set_transformed_response_headers(response, fullpath, statobj, None, cache_policy)
        return _apply_archive_replay_headers(
            response,
            trusted_viewer=True,
            fullpath=fullpath,
            display_path=display_path,
            content_type="text/html; charset=utf-8",
            is_archive_replay=is_archive_replay,
            request=request,
            config=config,
        )

    if preview_as_image_html:
        try:
            preview_query = request.GET.copy()
            preview_query.pop("preview", None)
            raw_image_url = request.path
            if preview_query:
                raw_image_url = f"{raw_image_url}?{urlencode(list(preview_query.lists()), doseq=True)}"
            wrapped = _render_image_preview_document(raw_image_url, display_path.name, request=request)
            response = HttpResponse(wrapped, content_type="text/html; charset=utf-8")
            _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
            return _apply_archive_replay_headers(
                response,
                fullpath=fullpath,
                display_path=display_path,
                content_type="text/html; charset=utf-8",
                is_archive_replay=is_archive_replay,
                request=request,
                config=config,
            )
        except (OSError, ValueError):
            pass

    if request.GET.get("preview") and not thumbnail and not preview_provider and not preview_as_text_html:
        try:
            raw_query = request.GET.copy()
            raw_query.pop("preview", None)
            raw_output_path = request.path
            if raw_query:
                raw_output_path = f"{raw_output_path}?{raw_query.urlencode()}"
            plugin_replay = render_plugin_full_response(
                display_path.name,
                raw_output_path,
                source_path=display_path,
                static_base=urljoin(request.path, posixpath.relpath("_static", posixpath.dirname(rel_path) or ".") + "/"),
                fallback_url=getattr(request, "archivebox_snapshot_url", "") or "",
                last_modified=http_date(statobj.st_mtime),
                # The hook may reuse this source validator as a replay cache key,
                # but it does not identify the generated viewer HTML itself.
                etag=etag or "",
                cache_control=f"{cache_policy}, max-age=60, stale-while-revalidate=300",
                content_encoding=encoding or "",
            )
            if plugin_replay is not None:
                body, replay_content_type, headers = plugin_replay
                response = HttpResponse(body, content_type=replay_content_type)
                for key, value in headers.items():
                    response.headers[key] = value
                return _apply_archive_replay_headers(
                    response,
                    fullpath=fullpath,
                    display_path=display_path,
                    content_type=replay_content_type,
                    is_archive_replay=is_archive_replay,
                    request=request,
                    config=config,
                )
        except (OSError, RuntimeError, ValueError):
            pass

    # Let replay providers claim opaque formats (e.g. WACZ) before inspecting
    # unknown files for extensionless text. Range requests always need bytes.
    unknown_source = content_type == "application/octet-stream" and request.GET.get("preview") and not thumbnail and not encoding
    if (preview_as_text_html or unknown_source) and not request.META.get("HTTP_RANGE"):
        # SingleFile pages often contain many megabytes of inline images.
        # Avoid building multiple escaped copies in the server. The browser
        # can read the original into the same inert Source / Article viewer.
        fetch_source = False
        if statobj.st_size > 10 * 1024 * 1024:
            fetch_source = (
                statobj.st_size <= 64 * 1024 * 1024
                and content_type.startswith("text/html")
                and not (is_archive_replay and config.SHOULD_NEUTER_RISKY_REPLAY)
                and "article" in get_file_previewers(rel_path, content_type, read_prefix=read_source)
            )
            decoded = "Loading…" if fetch_source else "File is too large to preview. Use Download."
        else:
            source = read_source()
            charset = "utf-16" if source.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
            decoded = source.decode(charset, errors="replace")
            if unknown_source and re.search(r"[\x00-\x08\x0e-\x1a\x1c-\x1f]", decoded):
                decoded = "Preview unavailable for this file type. Use Download."
        saved_images = {}
        replay_html = None
        original_url = getattr(request, "archivebox_snapshot_url", "")
        suffix = display_path.suffix.lower()
        if (
            original_url
            and document_root
            and suffix in {".md", ".markdown", ".html", ".htm"}
            and ("<img" in decoded.lower() or "![" in decoded)
        ):
            # Run the same replay hooks as direct HTML and Markdown views.
            # Keep the original bytes for Source and only send a second copy
            # when a plugin actually resolved resources in the rendered page.
            rendered = _render_markdown_document(decoded, request=request) if suffix in {".md", ".markdown"} else decoded
            rewritten, count = _rewrite_document_for_request(request, rendered, document_root, rel_path)
            if count:
                replay_html = rewritten
            # A host/path projection is independent of the tool that saved it.
            # Use only literal saved names, never URLs extracted from the text.
            for name in _load_file_inventory(document_root) or {}:
                relative = name.partition("/")[2]
                if (
                    "/" in relative
                    and (_file_type(name)[0] or "").startswith("image/")
                    and ".." not in name.split("/")
                    and not name.startswith(("/", "\\"))
                ):
                    root = "../" * rel_path.count("/")
                    saved_images[relative] = root + quote(name, safe="/") + "?raw=1"
        wrapped = _render_text_preview_document(
            decoded,
            display_path.name,
            saved_images=saved_images,
            original_url=original_url,
            replay_html=replay_html,
            fetch_source=fetch_source,
            request=request,
            passive_preview=is_archive_replay and config.SHOULD_NEUTER_RISKY_REPLAY and request.GET.get("previewer") == "article",
        )
        response = HttpResponse(wrapped, content_type="text/html; charset=utf-8")
        _set_transformed_response_headers(response, fullpath, statobj, None, cache_policy)
        return _apply_archive_replay_headers(
            response,
            fullpath=fullpath,
            display_path=display_path,
            content_type="text/html; charset=utf-8",
            is_archive_replay=is_archive_replay,
            request=request,
            config=config,
        )

    if (
        request.GET.get("preview")
        and not thumbnail
        and not request.GET.get("raw")
        and content_type.startswith("text/html")
        and not config.SHOULD_NEUTER_RISKY_REPLAY
    ):
        document_query = request.GET.copy()
        document_query.pop("preview", None)
        document_url = quote(request.path, safe="/")
        if document_query:
            document_url = f"{document_url}?{document_query.urlencode()}"
        response = HttpResponse(
            loader.render_to_string("static/html_preview.html", {"document_url": document_url, "title": display_path.name}),
            content_type="text/html; charset=utf-8",
        )
        _set_transformed_response_headers(response, fullpath, statobj, None, cache_policy)
        return _apply_archive_replay_headers(
            response,
            fullpath=fullpath,
            display_path=display_path,
            content_type="text/html; charset=utf-8",
            is_archive_replay=is_archive_replay,
            request=request,
            config=config,
        )

    if enrich_document and document_root is not None and request.method != "HEAD":
        try:
            source_text = read_source().decode("utf-8", errors="replace")
            with measure_replay_io(request, "document_transform", storage=False):
                rewritten, count = rewrite_saved_document(
                    source_text,
                    snapshot_root=document_root,
                    rel_path=rel_path,
                    content_type=content_type,
                    page_url=request.__dict__.get("archivebox_snapshot_url"),
                    document_url=request.build_absolute_uri(),
                )
            if count:
                response = HttpResponse(rewritten, content_type=content_type)
                _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
                return _apply_archive_replay_headers(
                    response,
                    fullpath=fullpath,
                    display_path=display_path,
                    content_type=content_type,
                    is_archive_replay=is_archive_replay,
                    request=request,
                    config=config,
                )
        except (OSError, ValueError, TypeError):
            pass

    # Heuristic fix: some archived HTML outputs are stored with HTML-escaped markup
    # or markdown sources. If so, render sensibly.
    if not request.GET.get("raw") and not preserve_plain_text and content_type.startswith(("text/plain", "text/html", "text/markdown")):
        # Read before handling render errors. A peer may see the inventory
        # before publication, so the normal upload and missing-file handlers
        # must still distinguish pending bytes from a permanent miss.
        max_unescape_size = 10 * 1024 * 1024
        raw = read_source() if statobj.st_size <= max_unescape_size else None
        thumbnail_error = None
        try:
            if raw is not None:
                if thumbnail and request.method == "HEAD":
                    # Metadata is sufficient. Do not open a cold FUSE payload
                    # or advertise the source size/range support for generated
                    # HTML whose byte length is not known without rendering it.
                    # CommonMiddleware would add Content-Length: 0 to an empty
                    # HttpResponse. An empty stream keeps that unknown field
                    # absent on the wire without opening any archived payload.
                    response = StreamingHttpResponse(iter(()), content_type=content_type)
                    _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
                    return _apply_archive_replay_headers(
                        response,
                        fullpath=fullpath,
                        display_path=display_path,
                        content_type=content_type,
                        is_archive_replay=is_archive_replay,
                        request=request,
                        config=config,
                    )
                decoded = raw.decode("utf-8", errors="replace")
                source_html = decoded if content_type.startswith("text/html") else None
                escaped_count = decoded.count("&lt;") + decoded.count("&gt;")
                tag_count = decoded.count("<")
                if escaped_count and escaped_count > tag_count * 2:
                    decoded = html.unescape(decoded)
                passive_html = thumbnail and content_type.startswith("text/html")
                if passive_html:
                    # Range applies to the selected representation, not its
                    # raw source. Ignore it for this generated preview; raw=1
                    # continues to serve exact stored byte ranges.
                    decoded = _passive_html_thumbnail(decoded)
                rewritten_html, rewritten_count = (decoded, 0)
                if content_type.startswith("text/html") and document_root:
                    rewritten_html, rewritten_count = _rewrite_document_for_request(
                        request,
                        decoded,
                        document_root,
                        rel_path,
                        source_html=source_html,
                    )
                    rewritten_html, link_count = _rewrite_original_domain_links(request, rewritten_html, rel_path)
                    rewritten_count += link_count
                markdown_candidate = _extract_markdown_candidate(decoded)
                if content_type.startswith("text/markdown") or _looks_like_markdown(markdown_candidate):
                    wrapped = _render_markdown_document(markdown_candidate, request=request)
                    wrapped, _rewrite_count = _rewrite_document_for_request(request, wrapped, document_root, rel_path)
                    wrapped = _apply_transformed_html_preview_style(wrapped)
                    response = HttpResponse(wrapped, content_type="text/html; charset=utf-8")
                    _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
                    return _apply_archive_replay_headers(
                        response,
                        fullpath=fullpath,
                        display_path=display_path,
                        content_type="text/html; charset=utf-8",
                        is_archive_replay=is_archive_replay,
                        request=request,
                        config=config,
                    )
                if (
                    rewritten_count
                    or passive_html
                    or (is_archive_replay and content_type.startswith("text/html") and request.__dict__.get("archivebox_snapshot_url"))
                ):
                    if not HTML_DOCUMENT_RE.match(rewritten_html):
                        rewritten_html = _apply_transformed_html_preview_style(rewritten_html)
                    if embedded and is_archive_replay and config.SHOULD_NEUTER_RISKY_REPLAY and view == "article":
                        # Keep the opaque origin and the original bytes on disk.
                        # Only the reader's HTML response needs the palette.
                        from archivebox.core.templatetags.core_tags import ui_color_scheme

                        scheme = ui_color_scheme({"request": request})
                        if scheme != "light":
                            css = loader.render_to_string("core/reader_theme.css.html", {"scheme": scheme})
                            rewritten_html += f"<style>{css}</style>"
                    response = HttpResponse(rewritten_html, content_type=content_type)
                    _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
                    return _apply_archive_replay_headers(
                        response,
                        fullpath=fullpath,
                        display_path=display_path,
                        content_type=content_type,
                        is_archive_replay=is_archive_replay,
                        request=request,
                        config=config,
                    )
                if escaped_count and escaped_count > tag_count * 2:
                    decoded = _apply_transformed_html_preview_style(decoded)
                    response = HttpResponse(decoded, content_type=content_type)
                    _set_transformed_response_headers(response, fullpath, statobj, encoding, cache_policy)
                    return _apply_archive_replay_headers(
                        response,
                        fullpath=fullpath,
                        display_path=display_path,
                        content_type=content_type,
                        is_archive_replay=is_archive_replay,
                        request=request,
                        config=config,
                    )
            elif thumbnail:
                # Keep the source-size guard without turning a valid capture
                # into an error card. Plugin declarations choose the preview;
                # saved MIME metadata excludes non-image thumbnail cards without
                # opening the oversized payload or scanning sibling files.
                body = ""
                if request.method != "HEAD":
                    from archivebox.core.routes_util import build_snapshot_url
                    from archivebox.plugins.discovery import get_snapshot_thumbnail_image_names
                    from archivebox.plugins.output_groups import snapshot_thumbnail_image_paths

                    snapshot = request.__dict__.get("archivebox_snapshot")
                    image_url = ""
                    if snapshot is not None:
                        results = snapshot.archiveresult_set.filter(
                            plugin__in=get_snapshot_thumbnail_image_names(),
                            status="succeeded",
                        ).only(
                            "snapshot_id",
                            "plugin",
                            "status",
                            "output_str",
                            "output_json",
                            "output_files",
                        )
                        if image := next(snapshot_thumbnail_image_paths(results), None):
                            image_url = build_snapshot_url(str(snapshot.id), image[1], request=request, config=config)
                    body = loader.render_to_string(
                        "static/thumbnail_fallback.html",
                        {
                            "image_url": image_url,
                            "path": rel_path,
                            "size": statobj.st_size,
                        },
                    )
                response = (
                    StreamingHttpResponse(iter(()), content_type="text/html; charset=utf-8")
                    if request.method == "HEAD"
                    else HttpResponse(body, content_type="text/html; charset=utf-8")
                )
                response.headers["Cache-Control"] = "no-store"
                return _apply_archive_replay_headers(
                    response,
                    fullpath=fullpath,
                    display_path=display_path,
                    content_type="text/html",
                    is_archive_replay=is_archive_replay,
                    request=request,
                    config=config,
                )
        except (OSError, UnicodeDecodeError, ValueError):
            if thumbnail:
                thumbnail_error = (500, "The thumbnail could not be rendered. Open the full capture to view it.")
        if thumbnail_error:
            # Never fall through to script-fetching raw HTML under a thumbnail
            # URL when transformation is unavailable. Full/raw URLs still work.
            status_code, message = thumbnail_error
            response = HttpResponse(message, status=status_code, content_type="text/plain; charset=utf-8")
            response.headers["Cache-Control"] = "no-store"
            return _apply_archive_replay_headers(
                response,
                fullpath=fullpath,
                display_path=display_path,
                content_type="text/plain",
                is_archive_replay=is_archive_replay,
                request=request,
                config=config,
            )

    # HEAD must not open the payload: a FUSE open can start remote downloads,
    # and ASGI consumes a streaming iterator even when no wire body is needed.
    remote_stream = pinned is None and request.method != "HEAD" and statobj.st_size and not enrich_document
    # Cache small complete reads only when a worker is configured to reclaim
    # them. Media seeks must never turn into full-object downloads.
    if remote_stream and not statobj.superseded and request.method == "GET" and "HTTP_RANGE" not in request.META:
        remote_stream = statobj.st_size > min(settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES, 8 * 1024 * 1024)
    remote_reader = None
    if remote_stream:
        from archivebox.storage.replay import RemoteFileReader

        remote_reader = RemoteFileReader(fullpath)
        ranged_file = remote_reader
        stream = ranged_file.stream() if _is_asgi_request(request) else ranged_file
    else:
        source = open_source()
        ranged_file = None if source is None else RangedFileReader(source)
        stream = _stream_ranged_file_async(ranged_file) if ranged_file is not None and _is_asgi_request(request) else ranged_file
    response = (
        HttpResponse(content_type=content_type)
        if stream is None
        else StreamingHttpResponse(
            stream,
            content_type=content_type,
        )
    )
    if ranged_file is not None and isinstance(response, StreamingHttpResponse) and response.is_async:
        # Django registers close() for synchronous streaming iterators, but an
        # async generator only exposes aclose(). A disconnect before its first
        # iteration (or after its last chunk) need not run the generator's
        # finally block, so the response must also own the already-open file.
        # ASGI calls response.close() in a worker thread, preserving the rule
        # that a slow FUSE close must never block the event loop.
        getattr(response, "_resource_closers").append(ranged_file.close)
    response.headers["Last-Modified"] = http_date(statobj.st_mtime)
    if etag:
        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = f"{cache_policy}, max-age=31536000, immutable"
    else:
        response.headers["Cache-Control"] = f"{cache_policy}, max-age=60, stale-while-revalidate=300"
    # The admin player links directly to a different snapshot origin, where
    # browsers ignore the download attribute unless the server opts in.
    if request.GET.get("raw") == "1" and request.GET.get("download") == "1":
        response.headers["Content-Disposition"] = content_disposition_header(True, display_path.name)
    elif is_text_like:
        response.headers["Content-Disposition"] = cast(str, content_disposition_header(False, display_path.name))
    if content_type.startswith("image/"):
        response.headers["Cache-Control"] = f"{cache_policy}, max-age=604800, immutable"
    if favicon_cache_control:
        response.headers["Cache-Control"] = favicon_cache_control

    # handle byte-range requests by serving chunk of file
    if stat.S_ISREG(statobj.st_mode):
        size = statobj.st_size
        if ranged_file is not None:
            # Capture manifests can grow after these headers are calculated.
            # Bound full responses too: reading to EOF can exceed Content-Length
            # and make the HTTP server abort an otherwise valid download.
            ranged_file.stop = size
        response["Content-Length"] = size
        response["Accept-Ranges"] = "bytes"
        response["X-Django-Ranges-Supported"] = "1"
        # Respect the Range header.
        if "HTTP_RANGE" in request.META:
            try:
                ranges = parse_range_header(request.META["HTTP_RANGE"], size)
            except ValueError:
                ranges = None
            # only handle syntactically valid headers, that are simple (no
            # multipart byteranges)
            if ranges is not None and len(ranges) == 1:
                start, stop = ranges[0]
                # A bounded preview often reads past the end of a small file.
                # A satisfiable range ends at EOF in that case (RFC 9110 §14.1.2).
                stop = min(stop, size)
                if start >= size or stop <= start:
                    # requested range not satisfiable
                    if ranged_file is not None:
                        ranged_file.close()
                    return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
                if ranged_file is not None:
                    ranged_file.start = start
                    ranged_file.stop = stop
                response["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
                response["Content-Length"] = stop - start
                response.status_code = 206
        if remote_reader is not None:
            remote_reader.open(open_source)
        if (
            is_archive_replay
            and ranged_file is not None
            and isinstance(response, StreamingHttpResponse)
            and response.is_async
            and response.status_code == 200
        ):
            # Only this reader owns a regular full-file body bounded by Content-Length.
            setattr(response, "_archivebox_fixed_length_file_stream", True)
    if encoding:
        response.headers["Content-Encoding"] = encoding
    if enrich_document:
        del response.headers["Last-Modified"]
        if request.method == "HEAD":
            # These fields need the transformed body. Omit rather than report
            # the source size or trigger a remote read just to answer HEAD.
            del response.headers["Content-Length"]
            del response.headers["Accept-Ranges"]
    return _apply_archive_replay_headers(
        response,
        fullpath=fullpath,
        display_path=display_path,
        content_type=content_type,
        is_archive_replay=is_archive_replay,
        request=request,
        config=config,
    )


def serve_static(request, path, version=None, **kwargs):
    """
    Serve static files below a given point in the directory structure or
    from locations inferred from the staticfiles finders.

    To use, put a URL pattern such as::

        from django.contrib.staticfiles import views

        path('<path:path>', views.serve)

    in your URLconf.

    It uses the django.views.static.serve() view to serve the found files.
    """

    normalized_path = posixpath.normpath(path).lstrip("/")
    from archivebox.core.staticfiles import _BUILTIN_STATIC_ROOT, _VALIDATED_STATIC_SOURCE, uses_default_staticfiles_sources

    qualified = getattr(request, "scope", {}).get(_VALIDATED_STATIC_SOURCE)
    absolute_path = qualified[1] if qualified and qualified[0] == normalized_path else finders.find(normalized_path)
    if not absolute_path:
        if path.endswith("/") or path == "":
            raise Http404("Directory indexes are not allowed here.")
        raise Http404(f"'{path}' could not be found")
    document_root, path = os.path.split(absolute_path)
    if request.GET.get("preview"):
        return serve_static_with_byterange_support(request, path, document_root=document_root, **kwargs)

    source = Path(absolute_path)
    try:
        file_stat = source.stat()
    except OSError as exc:
        raise Http404(f"'{normalized_path}' could not be found") from exc
    cache_key = get_static_cache_key()
    etag = f'"{cache_key}:{file_stat.st_mtime_ns}:{file_stat.st_size}"'
    modified = int(file_stat.st_mtime)
    response = get_conditional_response(request, etag=etag, last_modified=modified)
    if response is None:
        response = serve_static_with_byterange_support(request, path, document_root=document_root, check_modified_since=False, **kwargs)
    if response.status_code in (200, 206, 304):
        response.headers["ETag"] = etag
        response.headers["Last-Modified"] = http_date(modified)
        # A new file in an earlier finder can shadow this asset without
        # changing the URL, even if the current result is a built-in file.
        immutable = version == cache_key and not request.GET and not settings.DEBUG and uses_default_staticfiles_sources()
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if immutable else "public, no-cache"
        # Sandboxed file listings load the UI font from an opaque origin.
        # Match the installed file so overrides keep their own origin policy.
        if source.suffix == ".woff2" and source.parent == _BUILTIN_STATIC_ROOT / "fonts" / "open-sans":
            response.headers["Access-Control-Allow-Origin"] = "*"
    return response


def parse_range_header(header, resource_size):
    """
    Parses a range header into a list of two-tuples (start, stop) where `start`
    is the starting byte of the range (inclusive) and `stop` is the ending byte
    position of the range (exclusive).
    Returns None if the value of the header is not syntactically valid.
    https://github.com/satchamo/django/commit/2ce75c5c4bee2a858c0214d136bfcd351fcde11d
    """
    if not header or "=" not in header:
        return None

    ranges = []
    units, range_ = header.split("=", 1)
    units = units.strip().lower()

    if units != "bytes":
        return None

    for val in range_.split(","):
        val = val.strip()
        if "-" not in val:
            return None

        if val.startswith("-"):
            # suffix-byte-range-spec: this form specifies the last N bytes of an
            # entity-body
            start = resource_size + int(val)
            start = max(start, 0)
            stop = resource_size
        else:
            # byte-range-spec: first-byte-pos "-" [last-byte-pos]
            start, stop = val.split("-", 1)
            start = int(start)
            # the +1 is here since we want the stopping point to be exclusive, whereas in
            # the HTTP spec, the last-byte-pos is inclusive
            if stop:
                stop = int(stop) + 1
                if start >= stop:
                    return None
            else:
                # An open range starting beyond EOF is valid syntax but is
                # unsatisfiable; the response must be 416, not the full file.
                stop = resource_size

        ranges.append((start, stop))

    return ranges
