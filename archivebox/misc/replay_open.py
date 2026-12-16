"""Pin an archive file in the process that owns its cancellable FUSE lookup."""

import array
import ctypes
import errno
import os
import re
import signal
import socket
import struct
import sys
from pathlib import Path

# The isolated child only serves the socket. Importing the parent-side thread
# and process managers on every cold FUSE open competes with the web worker.
if __name__ != "__main__":
    import subprocess
    from collections import namedtuple
    import threading
    from concurrent.futures import Future
    from queue import Empty, SimpleQueue

    DirectoryEntryStat = namedtuple("DirectoryEntryStat", "st_mode st_size st_mtime target", defaults=(None,))

_PR_SET_PDEATHSIG = 1
_WORKER_SCRIPT = Path(__file__).absolute()
REPLAY_CASEFOLD_PATH = "archivebox.replay_casefold_path"
REPLAY_OPEN_FILES = "archivebox.replay_open_files"
REPLAY_SCAN_DIRECTORY = "archivebox.replay_scan_directory"
REPLAY_SELECT_OUTPUT_ROOT = "archivebox.replay_select_output_root"


class ReplayOpenCancelled(Exception):
    pass


def is_fuse_path(path):
    # Resolving a path to classify it could block on the lookup itself.
    filesystem = b""
    depth = -1
    path_bytes = os.fsencode(path)
    if sys.platform != "linux":
        return False
    with open("/proc/self/mountinfo", "rb") as mounts:
        for line in mounts:
            fields, sep, details = line.partition(b" - ")
            if not sep:
                continue
            mount = re.sub(rb"\\([0-7]{3})", lambda match: bytes((int(match[1], 8),)), fields.split()[4]).rstrip(b"/")
            if len(mount) >= depth and (path_bytes == mount or path_bytes.startswith(mount + b"/")):
                filesystem = details.split()[0]
                depth = len(mount)
    return filesystem in {b"fuse", b"fuseblk"} or filesystem.startswith(b"fuse.")


def select_output_root(paths):
    if len(paths) == 1:
        return paths[0]
    for path in paths[:-1]:
        if path.exists():
            return path
    legacy = paths[-1]
    if legacy.is_symlink():
        return legacy.resolve()
    return legacy if legacy.exists() else paths[0]


def casefold_archive_path(root: Path, rel_path: str) -> tuple[Path, str]:
    """Find differently-cased names only after the direct open failed."""
    relative = Path(rel_path)
    if not relative.parts:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), root)
    parent = root / relative.parent
    try:
        entries = os.scandir(parent)
    except (FileNotFoundError, NotADirectoryError):
        if relative.parent == Path("."):
            raise
        parent, _relative_parent = casefold_archive_path(root, relative.parent.as_posix())
        entries = os.scandir(parent)
    # Usually only the leaf is missing. Open its parent directly instead of
    # listing every ancestor (a snapshot can contain thousands of directories).
    with entries:
        name = _casefold_entry_name(entries, relative.name)
    if name is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), parent / relative.name)
    path = parent / name
    return path, path.relative_to(root).as_posix()


def _casefold_entry_name(entries, requested):
    folded = requested.casefold()
    candidate = None
    for entry in entries:
        if entry.name == requested:
            return requested
        if candidate is None and entry.name.casefold() == folded:
            candidate = entry.name
    return candidate


def _open_casefold_archive_path(root, relative, flags):
    relative = Path(relative)
    if not relative.parts:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), root)
    parent = root / relative.parent
    directory_flags = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
    try:
        directory = os.open(parent, directory_flags)
    except (FileNotFoundError, NotADirectoryError):
        if relative.parent == Path("."):
            raise
        parent, _ = casefold_archive_path(root, relative.parent.as_posix())
        directory = os.open(parent, directory_flags)
    try:
        try:
            fd = os.open(relative.name, flags, dir_fd=directory)
        except (FileNotFoundError, NotADirectoryError):
            # A miss must not repeat its ancestor lookups before scanning.
            # O_PATH keeps exact opens possible in search-only directories.
            listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=directory)
            try:
                with os.scandir(listing) as entries:
                    name = _casefold_entry_name(entries, relative.name)
            finally:
                os.close(listing)
            if name is None:
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), parent / relative.name)
            return (parent / name).relative_to(root).as_posix(), os.open(name, flags, dir_fd=directory)
        return (parent / relative.name).relative_to(root).as_posix(), fd
    finally:
        os.close(directory)


class ReplayOpenWorkers:
    def __init__(self, web_workers=1):
        self._idle = []
        self._lock = threading.Lock()
        # Keep the steady-state pool small, but don't discard every parallel
        # helper between the viewer, its assets and the next range reads.
        self._idle_limit = max(1, (os.process_cpu_count() or 1) // web_workers)
        self._burst = False
        self._launch_requests = SimpleQueue()
        self._launcher = None
        self._closed = False

    def _start(self, ready):
        try:
            receiver, sender = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            try:
                with sender:
                    process = subprocess.Popen(
                        [sys.executable, "-I", "-S", "-B", str(_WORKER_SCRIPT), str(sender.fileno()), str(os.getpid())],
                        pass_fds=(sender.fileno(),),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                    )
            except BaseException:
                receiver.close()
                raise
        except BaseException as exc:
            ready.set_exception(exc)
        else:
            ready.set_result((receiver, process))

    def _launch(self):
        timeout = None
        while True:
            try:
                request = self._launch_requests.get(timeout=timeout)
            except Empty:
                # Only trim idle helpers. A slow lookup still owns its process
                # until it completes or its request explicitly cancels it.
                with self._lock:
                    self._burst = False
                    excess = self._idle[self._idle_limit :]
                    del self._idle[self._idle_limit :]
                for channel, process in excess:
                    self._release(channel, process, reusable=False)
                timeout = None
                continue
            if request is None:
                break
            with self._lock:
                self._burst = True
            self._start(request)
            timeout = 30

    def close(self):
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
            launcher = self._launcher
            if launcher is not None:
                self._launch_requests.put(None)
        if launcher is not None:
            launcher.join()
        for receiver, process in idle:
            self._release(receiver, process, reusable=False)

    def _acquire(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("Replay file lookup pool is closed")
            if self._idle:
                return self._idle.pop()
            if self._launcher is None:
                # Linux binds parent-death to the creator thread, so a
                # reusable worker must outlive Django's request thread.
                # Don't make a synchronous view wait on its own ASGI loop.
                launcher = threading.Thread(target=self._launch, name="archivebox-replay-open", daemon=True)
                launcher.start()
                self._launcher = launcher
            ready = Future()
            self._launch_requests.put(ready)
        return ready.result()

    def _release(self, receiver, process, reusable):
        if reusable:
            with self._lock:
                limit = max(self._idle_limit, 4) if self._burst else self._idle_limit
                if not self._closed and len(self._idle) < limit:
                    self._idle.append((receiver, process))
                    return
        receiver.close()
        if not reusable:
            process.kill()
        process.wait()

    def open(self, path, flags, operation):
        return self._exchange(b"F" + struct.pack("!I", flags) + os.fsencode(path), path, operation)

    def select_root(self, paths, operation):
        root = Path(os.fsdecode(self._exchange(b"R" + b"\0".join(map(os.fsencode, paths)), paths[0], operation)))
        if not root.is_absolute():
            raise OSError(errno.EIO, "Archive root must be absolute", paths[0])
        return root

    def casefold(self, root, relative, flags, operation):
        request = b"C" + struct.pack("!I", flags) + os.fsencode(root) + b"\0" + os.fsencode(relative)
        encoded, fd = self._exchange(request, root / relative, operation)
        try:
            matched = Path(os.fsdecode(encoded))
            if matched.is_absolute() or not matched.parts or ".." in matched.parts:
                raise OSError(errno.EIO, "Invalid archive path response", root)
            return root / matched, matched.as_posix(), fd
        except BaseException:
            os.close(fd)
            raise

    def scan_directory(self, path, pinned_directory, operation):
        import json

        # Keep the already validated directory pinned across the handoff.
        pinned_fd = int(pinned_directory.name) if pinned_directory is not None else None
        result_fd = self._exchange(b"D" + os.fsencode(path), path, operation, send_fd=pinned_fd)
        with os.fdopen(result_fd, "r", encoding="ascii") as records:
            return [(name, DirectoryEntryStat(*fields)) for name, *fields in map(json.loads, records)]

    def _exchange(self, request, path, operation, *, send_fd=None):
        receiver, process = self._acquire()
        descriptors = array.array("i")
        reusable = False
        try:
            operation.attach_process(process)
            if operation.cancelled:
                raise ReplayOpenCancelled
            returns_path = request[:1] in {b"R", b"C"}
            if send_fd is None:
                receiver.send(request)
            else:
                rights = array.array("i", [send_fd])
                receiver.sendmsg([request], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
            payload, control, message_flags, _ = receiver.recvmsg(
                65540 if returns_path else 4,
                socket.CMSG_SPACE(descriptors.itemsize),
                socket.MSG_CMSG_CLOEXEC,
            )
            for level, kind, data in control:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    descriptors.frombytes(data[: len(data) - len(data) % descriptors.itemsize])
            if not operation.detach_process(process):
                raise ReplayOpenCancelled
            if len(payload) < 4 or message_flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                raise OSError(errno.EIO, "Archive file lookup process did not complete", path)
            (result,) = struct.unpack_from("!I", payload)
            if result and len(payload) == 4 and not descriptors:
                reusable = True
                raise OSError(result, os.strerror(result), path)
            if returns_path:
                has_fd = request[:1] == b"C"
                if result or len(payload) == 4 or len(descriptors) != int(has_fd) or b"\0" in payload[4:]:
                    raise OSError(errno.EIO, "Invalid archive path response", path)
                reusable = True
                if has_fd:
                    return payload[4:], descriptors.pop()
                return payload[4:]
            if result or len(payload) != 4 or len(descriptors) != 1:
                raise OSError(errno.EIO, "Invalid archive file lookup response", path)
            reusable = True
            return descriptors.pop()
        except OSError as exc:
            if operation.cancelled:
                raise ReplayOpenCancelled from exc
            raise
        finally:
            operation.detach_process(process)
            for fd in descriptors:
                os.close(fd)
            self._release(receiver, process, reusable)


def scan_directory_entries(source):
    with os.scandir(source) as directory:
        for entry in directory:
            if entry.name.startswith("."):
                continue
            try:
                yield entry.name, entry.stat(follow_symlinks=False)
            except OSError:
                continue


def _collect_directory_entries(path, pinned_fd):
    import json
    import stat
    from concurrent.futures import ThreadPoolExecutor
    from itertools import batched

    source = f"/proc/self/fd/{pinned_fd}" if pinned_fd is not None else os.fsdecode(path)

    def describe(entry):
        name, info = entry
        record = (name, info.st_mode, info.st_size, info.st_mtime)
        if not stat.S_ISLNK(info.st_mode):
            return record
        # Read the target path and metadata from the same pinned inode. The
        # caller still enforces the snapshot boundary before displaying either.
        try:
            target = os.open(os.path.join(source, name), os.O_PATH | os.O_CLOEXEC)
            try:
                resolved = os.readlink(f"/proc/self/fd/{target}")
                result = os.fstat(target)
                return (*record, (resolved, result.st_mode, result.st_size, result.st_mtime))
            finally:
                os.close(target)
        except OSError:
            return None

    # A directory can exceed the socket's packet size. Return a descriptor
    # to the results, not one IPC call for every remote metadata lookup.
    fd = os.memfd_create("archivebox-replay-directory", os.MFD_CLOEXEC)
    try:
        # Response directories can have hundreds of remote aliases. Overlap
        # those reads inside the cancellable scan instead of making a separate
        # round trip from the web worker for every link. Bound outstanding work.
        with os.fdopen(fd, "w", encoding="ascii", closefd=False) as out, ThreadPoolExecutor(max_workers=16) as pool:
            for batch in batched(scan_directory_entries(source), 64):
                parallel = any(stat.S_ISLNK(info.st_mode) for _, info in batch)
                for record in (pool.map if parallel else map)(describe, batch):
                    if record is not None:
                        out.write(json.dumps(record) + "\n")
        os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _send_lookup_descriptor(channel, fd, payload=b""):
    try:
        rights = array.array("i", [fd])
        channel.sendmsg([bytes(4), payload], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
    finally:
        os.close(fd)


def _serve_lookup_channel(channel_fd, parent_pid):
    # EOF cannot interrupt a child blocked in open(2) if its web worker dies.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0)):
        raise OSError(ctypes.get_errno(), "Could not bind lookup worker to its launcher")
    if os.getppid() != parent_pid:
        raise SystemExit(1)
    with socket.socket(fileno=channel_fd) as channel:
        while True:
            received = array.array("i")
            request, control, flags, _ = channel.recvmsg(
                65541,
                socket.CMSG_SPACE(received.itemsize),
                socket.MSG_CMSG_CLOEXEC,
            )
            for level, kind, data in control:
                if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                    received.frombytes(data[: len(data) - len(data) % received.itemsize])
            if received or request[:1] == b"D":
                try:
                    if request[:1] != b"D" or len(received) > 1 or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                        raise OSError(errno.EINVAL, "Invalid archive directory request")
                    fd = _collect_directory_entries(request[1:], received[0] if received else None)
                except OSError as exc:
                    channel.send(struct.pack("!I", exc.errno or errno.EIO))
                else:
                    _send_lookup_descriptor(channel, fd)
                finally:
                    for fd in received:
                        os.close(fd)
                continue
            if not request:
                return
            if flags & socket.MSG_TRUNC:
                channel.send(struct.pack("!I", errno.ENAMETOOLONG))
                continue
            if request[:1] == b"R":
                paths = tuple(Path(os.fsdecode(part)) for part in request[1:].split(b"\0"))
                try:
                    root = select_output_root(paths)
                except OSError as exc:
                    channel.send(struct.pack("!I", exc.errno or errno.EIO))
                else:
                    channel.send(bytes(4) + os.fsencode(root))
                continue
            if request[:1] == b"C":
                (mode,) = struct.unpack_from("!I", request, 1)
                root, _, relative = request[5:].partition(b"\0")
                try:
                    matched, fd = _open_casefold_archive_path(Path(os.fsdecode(root)), os.fsdecode(relative), mode)
                except OSError as exc:
                    channel.send(struct.pack("!I", exc.errno or errno.EIO))
                else:
                    _send_lookup_descriptor(channel, fd, os.fsencode(matched))
                continue
            if request[:1] != b"F":
                channel.send(struct.pack("!I", errno.EINVAL))
                continue
            (mode,) = struct.unpack_from("!I", request, 1)
            try:
                fd = os.open(request[5:], mode)
            except OSError as exc:
                channel.send(struct.pack("!I", exc.errno or errno.EIO))
            else:
                _send_lookup_descriptor(channel, fd)


if __name__ == "__main__":
    _serve_lookup_channel(int(sys.argv[1]), int(sys.argv[2]))
