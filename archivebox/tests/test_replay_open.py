import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from archivebox.core.replay_timing import ReplayIOOperation
from archivebox.misc.replay_open import ReplayOpenCancelled, ReplayOpenWorkers, is_fuse_path, select_output_root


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
        pid = workers._idle[0][1].pid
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
        read()
        assert workers._idle[0][1].pid == sibling
    finally:
        workers.close()
