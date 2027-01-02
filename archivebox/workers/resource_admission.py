"""Apply collection settings to the shared HTTP and capture resource budget."""

import logging

from django_machine_process.detect import cpu_capacity, DATA_DIR, LOW_DISK_THRESHOLD_GB, cgroup_paths, read_pressure
from django_abx_model_workers.resource_admission import ResourceAdmission as BaseResourceAdmission


class ResourceAdmission(BaseResourceAdmission):
    data_dir = DATA_DIR
    low_disk_threshold_gb = LOW_DISK_THRESHOLD_GB
    cpu_capacity = staticmethod(cpu_capacity)
    cgroup_paths = staticmethod(cgroup_paths)
    read_pressure = staticmethod(read_pressure)

    perf_trace_env = "ARCHIVEBOX_PERF_TRACE"
    task_label = "capture"
    logger = logging.getLogger(__name__)
    deferred_message = "Capture admission deferred for crawl %s: %s (active=%s slots=0 adaptive=%s)"
    decision_message = "Snapshot admission decision: configured=%s adaptive=%s active=%s slots=%s observed_cost=%s available=%s active_memory=%s parallel_available=%s pressure=%s"

    @staticmethod
    def minimum_free() -> int:
        from archivebox.config.django import CONFIG

        return int(getattr(CONFIG, "MEMORY_MIN_FREE", 0))


resource_admission = ResourceAdmission()


def _start_update_worker(database):
    from multiprocessing.util import Finalize
    from archivebox.config.django import setup_django
    from django.db import connection

    setup_django()
    if connection.settings_dict["NAME"] != database:
        raise RuntimeError("Update worker opened a different collection")
    from archivebox.machine.models import Process

    process = Process.current()
    Finalize(None, process.mark_exited, kwargs={"exit_code": 0}, exitpriority=1)


def update_snapshots(rows, operation, *, batch_size, wait_for_turn=None):
    """Stream one page of independent crawls at a time. Only IDs cross processes."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from contextlib import ExitStack
    from itertools import batched
    from multiprocessing import get_context
    from django.db import connection

    # Each process owns one renewable crawl/upload claim. Threads would
    # overwrite each other's Process.env. Spawn avoids inheriting live DB
    # connections, SQLite cursors and cloud clients from the scheduler.
    with ExitStack() as stack:
        pool = None
        for page in batched(rows, batch_size):
            groups = {}
            for row in page:
                groups.setdefault(row.crawl_id, []).append(row.pk)
            # Siblings can move the same crawl tree. Keep them on one worker
            # so they never lose a claim to another member of this pass.
            if wait_for_turn:
                wait_for_turn()
            if len(groups) > 1 and pool is None and not connection.in_atomic_block:
                limit = resource_admission.http_workers()
                if limit > 1:
                    pool = stack.enter_context(
                        ProcessPoolExecutor(
                            max_workers=min(16, limit),
                            mp_context=get_context("spawn"),
                            initializer=_start_update_worker,
                            initargs=(connection.settings_dict["NAME"],),
                        ),
                    )
            if pool is None:
                for crawl_id, ids in groups.items():
                    yield from operation(crawl_id, ids)
            else:
                pending = [pool.submit(operation, crawl_id, ids) for crawl_id, ids in groups.items()]
                try:
                    for future in as_completed(pending):
                        yield from future.result()
                finally:
                    for future in pending:
                        future.cancel()
