import os
import signal
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from archivebox.core.replay_timing import ReplayIOOperation
from archivebox.misc.replay_open import ReplayOpenCancelled, ReplayOpenWorkers, casefold_archive_path, is_fuse_path, select_output_root


def test_archive_casefold_preserves_resolved_relative_path(tmp_path):
    parent = tmp_path / "SubDirectory"
    parent.mkdir()
    file = parent / "Index.HTML"
    file.write_bytes(b"archive output")
    requested = "SubDirectory/index.html"
    expected = (file, "SubDirectory/Index.HTML")
    assert casefold_archive_path(tmp_path, requested) == expected
    with pytest.raises(FileNotFoundError):
        casefold_archive_path(tmp_path, "SubDirectory/missing")

    if sys.platform != "linux":
        return

    workers = ReplayOpenWorkers()

    def operation():
        return ReplayIOOperation("casefold_lookup", time.perf_counter(), threading.get_ident(), threading.get_native_id())

    flags = os.O_PATH | os.O_CLOEXEC

    def check_open(relative):
        matched, matched_relative, fd = workers.casefold(tmp_path, relative, flags, operation())
        try:
            assert (matched, matched_relative) == expected
            assert not os.get_inheritable(fd)
            assert Path(f"/proc/self/fd/{fd}").read_bytes() == b"archive output"
        finally:
            os.close(fd)

    try:
        check_open("subdirectory/index.html")
        worker = workers._idle[0][1]
        stage = worker.lookup_stage
        if stage is not None:
            assert stage[0] == 0
        with pytest.raises(FileNotFoundError):
            workers.casefold(tmp_path, "subdirectory/missing", flags, operation())
        if stage is not None:
            assert stage[0] == 0
        check_open(requested)
        check_open("SubDirectory/Index.HTML")
        assert workers._idle[0][1] is worker
        if stage is not None:
            assert stage[0] == 0
    finally:
        workers.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux O_PATH lookup")
def test_exact_casefold_open_does_not_list_parent(tmp_path, monkeypatch):
    from archivebox.misc import replay_open

    parent = tmp_path / "outputs"
    parent.mkdir()
    (parent / "Note.txt").write_bytes(b"output")

    def unexpected_scan(*args, **kwargs):
        pytest.fail("the exact filename does not require a directory listing")

    with monkeypatch.context() as patch:
        patch.setattr(replay_open.os, "scandir", unexpected_scan)
        stage = bytearray(1)
        relative, fd = replay_open._open_casefold_archive_path(tmp_path, "outputs/Note.txt", os.O_PATH | os.O_CLOEXEC, stage)
    try:
        assert relative == "outputs/Note.txt"
        assert replay_open.LOOKUP_STAGES[stage[0]] == "exact_leaf"
        assert Path(f"/proc/self/fd/{fd}").read_bytes() == b"output"
    finally:
        os.close(fd)


def test_owned_replay_file_worker_reuses_and_cancels_one_lookup(tmp_path):
    target = tmp_path / "archived.txt"
    target.write_bytes(b"owned archive data")
    assert not is_fuse_path(target)
    if sys.platform != "linux":
        return

    workers = ReplayOpenWorkers()

    def new_operation():
        return ReplayIOOperation("output_path_open", time.perf_counter(), threading.get_ident(), threading.get_native_id())

    def read():
        fd = workers.open(target, os.O_CLOEXEC | os.O_PATH, new_operation())
        try:
            assert not os.get_inheritable(fd)
            assert Path(f"/proc/self/fd/{fd}").read_bytes() == b"owned archive data"
        finally:
            os.close(fd)

    try:
        read()
        worker = workers._idle[0][1]
        pid = worker.pid
        assert os.getpgid(pid) != os.getpgrp()
        # stop_own_supervisord_process also targets descendants outside the group.
        os.kill(pid, signal.SIGTERM)
        stage = worker.lookup_stage
        read()
        assert workers._idle[0][1].pid == pid
        with pytest.raises(FileNotFoundError):
            workers.open(tmp_path / "missing", os.O_CLOEXEC | os.O_PATH, new_operation())
        assert workers._idle[0][1].pid == pid

        current = tmp_path / "current-layout"
        current.mkdir()
        legacy = tmp_path / "legacy-layout"
        legacy.symlink_to(target)
        candidates = (current, legacy)
        assert workers.select_root(candidates, new_operation()) == select_output_root(candidates) == current
        current.rmdir()
        assert workers.select_root(candidates, new_operation()) == select_output_root(candidates) == target
        assert workers._idle[0][1].pid == pid

        fifo = tmp_path / "no-writer"
        os.mkfifo(fifo)
        blocked = new_operation()
        with ThreadPoolExecutor(1) as executor:
            wait = executor.submit(workers.open, fifo, os.O_CLOEXEC | os.O_RDONLY, blocked)
            deadline = time.monotonic() + 2
            try:
                while blocked.process_id is None and not wait.done() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert blocked.process_id == pid
                assert not wait.done()
                read()
                sibling = workers._idle[0][1].pid
                assert sibling != pid
            finally:
                blocked.cancel()
            with pytest.raises(ReplayOpenCancelled):
                wait.result(timeout=2)
        assert blocked.process_id is None
        if stage is not None:
            assert stage.closed
        read()
        assert workers._idle[0][1].pid == sibling
    finally:
        workers.close()


def test_parallel_replay_opens_reuse_processes_between_bursts(tmp_path):
    if sys.platform != "linux":
        return

    # Named pipes hold each real open until all four requests are in flight.
    # An instant local file open would let the same process serve every call.
    paths = [tmp_path / str(index) for index in range(4)]
    for path in paths:
        os.mkfifo(path)
    workers = ReplayOpenWorkers(web_workers=os.process_cpu_count() or 1)
    try:
        with ThreadPoolExecutor(len(paths)) as executor:
            previous = None
            for _ in range(2):
                operations = [
                    ReplayIOOperation("output_path_open", time.perf_counter(), threading.get_ident(), threading.get_native_id())
                    for path in paths
                ]
                opens = [executor.submit(workers.open, path, os.O_RDONLY | os.O_CLOEXEC, op) for path, op in zip(paths, operations)]
                try:
                    deadline = time.monotonic() + 5
                    while not all(op.process_id for op in operations) and time.monotonic() < deadline:
                        time.sleep(0.01)
                    pids = {op.process_id for op in operations}
                    assert None not in pids and len(pids) == len(paths)
                    if previous is not None:
                        assert pids == previous
                    previous = pids
                    for path, future in zip(paths, opens):
                        with path.open("r+b", buffering=0) as writer:
                            writer.write(b"x")
                            with os.fdopen(future.result(timeout=2), "rb") as reader:
                                assert reader.read(1) == b"x"
                finally:
                    for op in operations:
                        op.cancel()
                assert {process.pid for _, process in workers._idle} == pids
    finally:
        workers.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux O_PATH descriptors")
def test_owned_directory_scan_uses_pinned_directory_and_reuses_worker(tmp_path):
    path = tmp_path / "output"
    path.mkdir()
    (path / "file.txt").write_text("archive output")
    (path / "alias").symlink_to("file.txt")
    (path / ".hidden").touch()
    pinned_fd = os.open(path, os.O_PATH | os.O_DIRECTORY)
    workers = ReplayOpenWorkers()

    def operation():
        return ReplayIOOperation("directory_scan", time.perf_counter(), threading.get_ident(), threading.get_native_id())

    try:
        path.rename(tmp_path / "original")
        path.mkdir()
        (path / "replacement").touch()

        entries = dict(workers.scan_directory(path, Path(f"/proc/self/fd/{pinned_fd}"), operation()))
        assert set(entries) == {"file.txt", "alias"}
        assert entries["file.txt"].st_size == len("archive output")
        assert stat.S_ISLNK(entries["alias"].st_mode)
        resolved, mode, size, _ = entries["alias"].target
        assert Path(resolved) == tmp_path.resolve() / "original/file.txt"
        assert stat.S_ISREG(mode) and size == len("archive output")
        pid = workers._idle[0][1].pid

        with pytest.raises(FileNotFoundError):
            workers.scan_directory(path / "missing", None, operation())
        assert set(dict(workers.scan_directory(path, None, operation()))) == {"replacement"}
        assert workers._idle[0][1].pid == pid
    finally:
        workers.close()
        os.close(pinned_fd)
