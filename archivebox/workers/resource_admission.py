"""Apply collection settings to the shared HTTP and capture resource budget."""

import logging

from django_machine_process.detect import cpu_capacity, DATA_DIR, LOW_DISK_THRESHOLD_GB, cgroup_paths, read_pressure
from django_model_workers.resource_admission import ResourceAdmission as BaseResourceAdmission

from archivebox.workers.request_activity import request_stats


class ResourceAdmission(BaseResourceAdmission):
    data_dir = DATA_DIR
    low_disk_threshold_gb = LOW_DISK_THRESHOLD_GB
    cpu_capacity = staticmethod(cpu_capacity)
    cgroup_paths = staticmethod(cgroup_paths)
    read_pressure = staticmethod(read_pressure)

    @staticmethod
    def slow_pending_requests(now) -> int:
        return request_stats.slow_pending_requests(now)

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
