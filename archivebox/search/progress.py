"""Activity sampled by the existing HTTP stream. Only the search worker writes it."""

import json
import os
import sys
import time

from django_abx_search.stream import SearchProgress as BaseSearchProgress
from archivebox.plugins.output_groups import display_plugin_name


class SearchProgress(BaseSearchProgress):
    def __init__(self):
        super().__init__()
        self.first_result_trace = {"created_ns": time.monotonic_ns()} if os.environ.get("ARCHIVEBOX_PERF_TRACE") == "1" else None

    def mark_first_result(self, phase):
        if self.first_result_trace is not None:
            self.first_result_trace.setdefault(phase, time.monotonic_ns())

    def print_first_result_trace(self):
        if self.first_result_trace is None:
            return
        trace = self.first_result_trace.copy()
        if "native_page_started" in trace:
            started = trace["created_ns"]
            marks_ms = {
                name: round((stamp - started) / 1_000_000, 3)
                for name, stamp in trace.items()
                if name not in ("created_ns", "native_page_cpu_ns")
            }
            if "native_page_cpu_ns" in trace:
                marks_ms["native_page_cpu"] = round(trace["native_page_cpu_ns"] / 1_000_000, 3)
            print(f"PERF_TRACE label=archivebox.search.first_result ms={json.dumps(marks_ms)}", file=sys.stderr, flush=True)

    def sample(self):
        key, data = super().sample()
        if "provider" in data:
            data["provider"] = display_plugin_name(data["provider"])
        return key, data
