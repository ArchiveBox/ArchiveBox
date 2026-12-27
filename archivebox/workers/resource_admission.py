"""Measured resource pressure and memory headroom for capture and HTTP admission."""

import math
import logging
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import psutil

from archivebox.machine.detect import DATA_DIR, LOW_DISK_THRESHOLD_GB, cgroup_paths, read_pressure


RESOURCE_RECHECK_SECONDS = 2.0
IDLE_SNAPSHOT_HEADROOM_BYTES = 2 * 1024**3
# Scheduling policy, not a minimum-RAM claim: stop increasing extraction
# load when all non-idle work loses at least one second out of ten to memory
# stalls. Require both recent and rolling pressure so transient reclaim does
# not indefinitely starve otherwise viable work on small hosts.
MEMORY_FULL_STALL_PERCENT = 10.0
IO_FULL_STALL_PERCENT = 10.0
IO_SATURATION_PERCENT = 90.0
# CPU has no system-wide "full" signal: use runnable work waiting for CPU.
# Ordinary runnable competition is expected; defer new work when it occupies
# at least half of both the recent interval and the rolling ten-second window.
CPU_SOME_STALL_PERCENT = 50.0
ZRAM_DEVICE_NAME = re.compile(r"zram\d+")


def snapshot_pressure(reason: str | None, *, active: int, io_full_percent: float) -> str | None:
    # CPU "some" means at least one runnable task waited. Shared services
    # can keep it high even when the runner is idle. It constrains parallel
    # work, while quota exhaustion and combined pressure still stop starts.
    if reason == "cpu stalls" and active == 0:
        return None
    # Replay shares the capture cgroup. It can keep PSI above the parallel
    # admission threshold indefinitely even when no snapshot is running.
    # Use the HTTP saturation limit for one capture only. Mixed pressure,
    # memory headroom and the cost of the last capture still block admission.
    if reason == "io stalls" and active == 0 and io_full_percent < IO_SATURATION_PERCENT:
        return None
    return reason


def snapshot_memory_requirement(observed_cost: int, *, active: bool) -> int:
    # An idle runner must be able to measure cheaper work; otherwise the
    # capture that set an old peak can prevent the estimate from ever falling.
    return observed_cost if active else min(observed_cost, IDLE_SNAPSHOT_HEADROOM_BYTES)


def zfs_arc_reclaimable_bytes(meminfo: dict[str, int], arc: dict[str, int], pc_percent: int) -> int:
    """Estimate clean ZFS data outside Linux MemAvailable, in bytes."""
    # A container can see a virtualized meminfo alongside host-wide ARC stats.
    if meminfo["MemTotal"] != arc["memory_all_bytes"]:
        return 0
    # Follow OpenZFS arc_evictable_memory() in module/os/linux/zfs/arc_os.c.
    # The shrinker protects a fraction of file cache in addition to enforcing
    # c_min. Count only evictable data, excluding metadata and any non-slab
    # reclaimable memory Linux could already have included in MemAvailable.
    file_cache = meminfo["Active(file)"] + meminfo["Inactive(file)"]
    floor = max(arc["c_min"], min(arc["c_max"], file_cache // 100 * pc_percent))
    clean = arc["mru_evictable_data"] + arc["mfu_evictable_data"]
    counted = max(0, meminfo["KReclaimable"] - meminfo["SReclaimable"])
    return max(0, min(clean, arc["size"] - floor) - counted)


def zram_swap_identifiers(sys_block: Path = Path("/sys/block")) -> set[str]:
    """Return zram block names and major:minor IDs known to sysfs."""
    identifiers = set()
    for device in sys_block.glob("zram*"):
        if ZRAM_DEVICE_NAME.fullmatch(device.name):
            identifiers.add(device.name)
            try:
                identifiers.add((device / "dev").read_text().strip())
            except OSError:
                pass
    return identifiers


def swap_source_identifiers(filename: str) -> set[str]:
    """Identify a swap source by its visible name and, for block devices, ID."""
    identifiers = {Path(filename).name}
    try:
        source = os.stat(filename)
        if stat.S_ISBLK(source.st_mode):
            identifiers.add(f"{os.major(source.st_rdev)}:{os.minor(source.st_rdev)}")
    except OSError:
        pass
    return identifiers


def disk_backed_swap_free_bytes(swaps: str, zram_identifiers: set[str]) -> int:
    """Sum free active swap except zram, whose capacity is already backed by RAM."""
    lines = swaps.splitlines()
    free_kib = 0
    for line in lines[1:]:  # /proc/swaps starts with a column header
        fields = line.split()
        if len(fields) < 5:
            continue
        filename, _, size_kib, used_kib, _ = fields[:5]
        source_ids = swap_source_identifiers(filename)
        if source_ids & zram_identifiers or any(ZRAM_DEVICE_NAME.fullmatch(name) for name in source_ids):
            continue
        try:
            free_kib += max(0, int(size_kib) - int(used_kib))
        except ValueError:
            continue
    return free_kib * 1024


def host_swap_free_bytes(meminfo_swap_free: int) -> int:
    """Use only independently backed swap as extra capacity on Linux."""
    if not sys.platform.startswith("linux"):
        try:
            return psutil.swap_memory().free
        except OSError:
            # macOS can expose RAM usage while denying the swap sysctl.
            # Grant no extra capacity for swap we could not measure.
            return 0
    try:
        swaps = Path("/proc/swaps").read_text()
    except OSError:
        # If Linux swap sources cannot be classified, fail closed rather than
        # treating potentially RAM-backed zram capacity as extra headroom.
        return 0
    disk_free = disk_backed_swap_free_bytes(swaps, zram_swap_identifiers())
    return min(max(0, meminfo_swap_free), disk_free)


class ProcessTreeMemorySample(NamedTuple):
    finished_unix_ns: int
    pss_bytes: int
    swap_bytes: int
    rss_fallback_bytes: int

    @property
    def total_bytes(self) -> int:
        return self.pss_bytes + self.swap_bytes + self.rss_fallback_bytes


class ResourceAdmission:
    def __init__(self):
        self._stalls: dict[str, tuple[int, float]] = {}
        self._cpu_throttled: dict[str, tuple[int, float]] = {}
        self._checked_at = float("-inf")
        self._reason: str | None = None
        self.io_stall_diagnostic = ""
        self._io_stalled = False
        self._pressure_percent: dict[str, float] = {}
        self._scoped_cpu_stalled: bool | None = None
        self._scoped_cpu_waiting = False
        self._cpu_quota_throttling = False
        self.http_sample: dict | None = None
        self._http_pressure_since: float | None = None
        self._last_http_sample: float | None = None
        self._http_cpu: dict[str, tuple[float, float]] = {}
        self.observed_snapshot_cost: int | None = None
        self._sampling = threading.Lock()
        self._sample_finished = float("-inf")
        self._tree_sample: ProcessTreeMemorySample | None = None
        self._concurrency = 1
        self._last_growth = float("-inf")

    def cpu_capacity(self) -> float:
        cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        for path in cgroup_paths():
            try:
                quota, period = (path / "cpu.max").read_text().split()
                if quota != "max":
                    cpus = min(cpus, int(quota) / int(period))
            except (OSError, ValueError, ZeroDivisionError):
                continue
        return float(cpus)

    def snapshot_limit(self, configured: int) -> int:
        cpus = max(1, math.ceil(self.cpu_capacity()))
        # CPU quota bounds parallel work; measured memory admission is done
        # only after the first complete snapshot establishes its actual cost.
        return max(1, min(configured or cpus, cpus))

    def http_workers(self) -> int:
        from archivebox.config.django import CONFIG

        # A Django request thread can render on only one CPU per process.
        # Size independent interpreters to the actual quota, while reserving
        # RAM for their Django/plugin state before any request is admitted.
        # Keep the existing one-worker floor on small collections and honor
        # WEB_CONCURRENCY separately when an operator explicitly sizes workers.
        headroom = self.memory_headroom(minimum_free=int(getattr(CONFIG, "MEMORY_MIN_FREE", 0)), include_swap=False, respect_high=True)
        return max(1, min(math.ceil(self.cpu_capacity()), headroom // (512 * 1024 * 1024)))

    def observe_http_cpu(self, source: str, used: float, capacity: float, now: float) -> float | None:
        previous = self._http_cpu.get(source)
        self._http_cpu[source] = (used, now)
        if previous is None or now - previous[1] < 0.25 or used < previous[0] or capacity <= 0:
            return None
        return 100 * (used - previous[0]) / (now - previous[1]) / capacity

    def sustained_http_limit(self, limit: int | None, *, slow: int, now: float) -> int | None:
        # A capture can saturate the shared quota even when HTTP is healthy.
        # Require a backlog of slow responses for a full PSI window. A single
        # stuck replay or a burst of newly arrived requests cannot trip this.
        previous, self._last_http_sample = self._last_http_sample, now
        if limit is None or slow < max(2, min(32, limit // 2)):
            self._http_pressure_since = None
            return None
        if self._http_pressure_since is None or previous is None or now - previous > 2 * RESOURCE_RECHECK_SECONDS:
            self._http_pressure_since = now
        return limit if now - self._http_pressure_since >= 10 else None

    def http_request_limit(self, workers: int, active: int) -> int | None:
        from archivebox.workers.request_activity import slow_pending_requests

        budget = self.http_limit(workers, active)
        assert self.http_sample is not None
        now = self.http_sample["sampled_at"]
        limit = self.sustained_http_limit(budget, slow=slow_pending_requests(now), now=now)
        if self.http_sample["memory_headroom_bytes"] <= 0:
            from archivebox.config.django import CONFIG

            # The automatic 10% margin follows the same sustained-load rule.
            # Keep the operator's hard RAM floor: crossing it kills hook trees.
            if not self.memory_headroom(minimum_free=int(getattr(CONFIG, "MEMORY_MIN_FREE", 0)), include_swap=False, respect_high=True):
                limit = budget
        self.http_sample["limit"] = limit
        return limit

    def http_limit(self, workers: int, active: int) -> int | None:
        workers = max(1, workers)
        cpu_capacity = self.cpu_capacity()
        utilizations = {}
        # Measure consumed CPU, not runnable waiting time or a fixed number of
        # requests per core. I/O-bound requests can share otherwise idle CPUs.
        times = psutil.cpu_times()
        busy = sum(getattr(times, name, 0) for name in ("user", "nice", "system", "irq", "softirq", "steal"))
        utilization = self.observe_http_cpu("host", busy, psutil.cpu_count() or 1, time.monotonic())
        if utilization is not None:
            utilizations["host"] = utilization
        # One Python worker can exhaust its GIL while sibling workers and host
        # CPUs remain idle. Its own consumed CPU is an independent bottleneck.
        process_times = psutil.Process().cpu_times()
        worker_capacity = min(1, cpu_capacity) if sys._is_gil_enabled() else cpu_capacity
        utilization = self.observe_http_cpu("worker", process_times.user + process_times.system, worker_capacity, time.monotonic())
        if utilization is not None:
            utilizations["worker"] = utilization
        for path in cgroup_paths():
            try:
                quota, period = (path / "cpu.max").read_text().split()
                if quota == "max":
                    continue
                stat = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
                utilization = self.observe_http_cpu(
                    str(path),
                    int(stat["usage_usec"]) / 1_000_000,
                    int(quota) / int(period),
                    time.monotonic(),
                )
                if utilization is not None:
                    utilizations["CPU quota"] = max(utilizations.get("CPU quota", 0), utilization)
            except (OSError, ValueError, KeyError, ZeroDivisionError):
                continue
        self.resource_pressure()
        memory_gaps: dict[str, int] = {}
        headroom = self.http_memory_headroom(gaps=memory_gaps)
        reasons = []
        # A busy sibling can consume the entire host without keeping this
        # server off CPU. Prefer measured scheduling contention in the server's
        # cgroup; without a valid scoped observation, keep the host backstop.
        # Keep the host backstop when local tasks are already waiting for CPU
        # but the rolling average still reflects the preceding quiet period.
        # Quota throttling can independently limit a fractional CPU allocation.
        host_backstop = not self._scoped_cpu_stalled and (
            self._scoped_cpu_stalled is None or self._scoped_cpu_waiting or self._cpu_quota_throttling
        )
        saturated = {source: pct for source, pct in utilizations.items() if pct >= 90 and (source != "host" or host_backstop)}
        if saturated:
            source = max(saturated, key=saturated.__getitem__)
            reasons.append(f"{source} CPU utilization {saturated[source]:.1f}%")
        if self._scoped_cpu_stalled:
            reasons.append("app CPU stalls")
        if headroom <= 0:
            reasons.append("memory reserve reached")
        if self._pressure_percent.get("io", 0) >= IO_SATURATION_PERCENT:
            reasons.append("I/O stalls at least 90%")
        pressure = ", ".join(reasons) or None
        # The concurrency budget is a backstop only after measured saturation,
        # never evidence of overload itself. Do not learn a smaller budget from
        # a momentarily idle worker: that would repeatedly collapse it to one
        # slot while unrelated host work consumes CPU, starving HTTP recovery.
        limit = max(2, int(cpu_capacity * 8 / workers)) if pressure else None
        if headroom <= 0:
            # Preserve admitted work and the save reserve, without increasing
            # ordinary concurrency while the measured RAM reserve is exhausted.
            limit = min(limit, max(1, active) + 1) if limit is not None else max(1, active) + 1
        # Publish one completed sample for HTTP diagnostics. Rejected requests
        # must never trigger /proc, cgroup, psutil or database measurements.
        self.http_sample = {
            "sampled_at": time.monotonic(),
            "limit": limit,
            "workers": workers,
            "cpu_capacity": cpu_capacity,
            "cpu_percent": max(utilizations.values(), default=None),
            "cpu_utilization_percent": utilizations,
            "memory_headroom_bytes": headroom,
            "_memory_headroom_gaps": memory_gaps,
            "pressure": pressure,
            "pressure_percent": dict(self._pressure_percent),
            "_io_stalled": self._io_stalled,
            "limiting_resource": pressure,
        }
        return limit

    def concurrency_limit(self, ceiling: int, *, pressure: bool, now: float, partial_pressure: bool = False, initial: int = 1) -> int:
        if pressure and partial_pressure:
            # Shared services can keep pressure high. Keep serial admission
            # until a fresh PSI sample clears, without restarting the growth
            # clock on each poll. A recent hard backoff still takes precedence.
            self._concurrency = 1
            if self._last_growth == float("-inf"):
                self._last_growth = now
        elif pressure:
            self._concurrency = max(1, self._concurrency // 2)
            self._last_growth = now
        elif self._concurrency < ceiling and now - self._last_growth >= 10:
            # With a memory estimate, independent plugin limits can fill
            # several slots at once. Never jump back up after pressure.
            target = initial if self._last_growth == float("-inf") else 1
            self._concurrency = min(ceiling, max(target, self._concurrency + 1))
            self._last_growth = now
        return min(ceiling, self._concurrency)

    def additional_snapshot_slots(
        self,
        configured: int,
        active: int,
        observed_cost: int | None,
        *,
        crawl_id: str | None = None,
        minimum_free: int = 0,
        active_memory: int | None = None,
        initial: int = 1,
    ) -> int:
        slots, _ = self.snapshot_slot_decision(
            configured,
            active,
            observed_cost,
            crawl_id=crawl_id,
            minimum_free=minimum_free,
            active_memory=active_memory,
            initial=initial,
        )
        return slots

    def snapshot_slot_decision(
        self,
        configured: int,
        active: int,
        observed_cost: int | None,
        *,
        crawl_id: str | None = None,
        minimum_free: int = 0,
        active_memory: int | None = None,
        initial: int = 1,
    ) -> tuple[int, str | None]:
        # Partial pressure permits one capture. Keep the actual sample for
        # diagnostics even when it only blocks the parallel slots.
        measured = self.resource_pressure()
        io_full_percent = self._pressure_percent.get("io", 100)
        pressure = snapshot_pressure(measured, active=active, io_full_percent=io_full_percent)
        partial = measured is not None and snapshot_pressure(measured, active=0, io_full_percent=io_full_percent) is None
        # Both the hook and the parallel admission check need the same
        # estimate. Only count bytes still needed to fill the current window.
        cost = observed_cost or 0
        required = max(0, configured - active) * cost + max(0, active * cost - max(0, active_memory or 0))
        headroom = self.memory_headroom(minimum_free=minimum_free, required_memory=required)
        if pressure or headroom <= 0:
            reason = pressure or f"memory headroom {headroom} bytes"
            self.concurrency_limit(configured, pressure=True, now=time.monotonic(), partial_pressure=partial and headroom > 0)
            io_stall = self.io_stall_diagnostic if "io stalls" in reason.split(", ") else ""
            logging.getLogger(__name__).warning(
                "Capture admission deferred for crawl %s: %s (active=%s slots=0 adaptive=%s)",
                crawl_id,
                f"{reason}; {io_stall}" if io_stall else reason,
                active,
                self._concurrency,
            )
            return 0, reason
        if not observed_cost:
            # Stage one complete real capture before spending memory on parallel
            # hook trees. Even this warmup must wait for resource pressure to clear.
            return self.slots_for_headroom(configured, active, observed_cost, headroom), None
        previous_limit = self._concurrency
        slots = self.slots_for_headroom(configured, active, observed_cost, headroom, active_memory=active_memory)
        first_slot = int(active == 0)
        parallel_headroom = None
        # Partial pressure already rules out parallel work. Only sample
        # the HTTP reserve when it can affect the admission decision.
        if slots > first_slot and not partial:
            # Cache reclaim and swap can let a capture run, but parallel
            # captures must leave the RAM that HTTP already reserves.
            parallel_headroom = self.http_memory_headroom(minimum_free=minimum_free, required_memory=required)
            parallel_slots = self.slots_for_headroom(configured, active, observed_cost, parallel_headroom, active_memory=active_memory)
            slots = min(slots, max(first_slot, parallel_slots))
        ceiling, slots = self.refill_slots(configured, active, slots, now=time.monotonic(), partial=partial, initial=initial)
        if ceiling != previous_limit or slots < max(0, configured - active):
            logging.getLogger(__name__).info(
                "Snapshot admission decision: configured=%s adaptive=%s active=%s slots=%s observed_cost=%s available=%s active_memory=%s parallel_available=%s pressure=%s",
                configured,
                ceiling,
                active,
                slots,
                observed_cost,
                headroom,
                active_memory,
                parallel_headroom,
                f"{measured} {self.io_stall_diagnostic}" if measured else "none",
            )
        if not slots and not active:
            required_memory = snapshot_memory_requirement(observed_cost, active=False)
            return slots, f"memory headroom {headroom} bytes below capture requirement {required_memory} bytes"
        return slots, None

    def refill_slots(
        self,
        configured: int,
        active: int,
        slots: int,
        *,
        now: float,
        partial: bool = False,
        initial: int = 1,
    ) -> tuple[int, int]:
        """Apply the shared concurrency limit to the slots that fit this crawl."""
        # Only grow into slots that fit. While captures are running, their
        # measured growth can also invalidate a previously learned limit.
        # Otherwise one release of RAM can start several hook trees at once.
        capacity = min(configured, active + slots)
        # Concurrent crawls share this estimate. A smaller crawl's configured
        # ceiling limits its own slots, but says nothing about host capacity.
        if active and capacity < configured:
            self._concurrency = min(self._concurrency, capacity)
        ceiling = self.concurrency_limit(
            capacity,
            pressure=partial,
            now=now,
            partial_pressure=partial,
            initial=initial,
        )
        return ceiling, max(0, ceiling - active)

    @staticmethod
    def slots_for_headroom(
        configured: int,
        active: int,
        observed_cost: int | None,
        available: int,
        *,
        active_memory: int | None = None,
    ) -> int:
        if not observed_cost:
            return int(active == 0 and configured > 0 and available > 0)
        slots = max(0, configured - active)
        if observed_cost > 0:
            # Free headroom already excludes the active capture's allocation.
            # Reserve its remaining growth to peak, without charging those
            # resident bytes twice. Unknown/overlapping measurements retain
            # the full conservative reservation; excess usage adds no credit.
            remaining_growth = max(0, active * observed_cost - max(0, active_memory or 0))
            unpromised = max(0, available - remaining_growth)
            affordable = unpromised // observed_cost
            if not active and available >= snapshot_memory_requirement(observed_cost, active=False):
                affordable = max(1, affordable)
            slots = min(slots, affordable)
        return slots

    def http_memory_headroom(self, *, minimum_free: int = 0, required_memory: int = 0, gaps: dict[str, int] | None = None) -> int:
        from archivebox.config.django import CONFIG

        return self.memory_headroom(
            minimum_free=max(minimum_free, int(getattr(CONFIG, "MEMORY_MIN_FREE", 0))),
            include_swap=False,
            respect_high=True,
            reserve_fraction=0.1,
            required_memory=required_memory,
            gaps=gaps,
        )

    def memory_headroom(
        self,
        *,
        minimum_free: int = 0,
        required_memory: int = 0,
        include_swap: bool = True,
        respect_high: bool = False,
        reserve_fraction: float = 0,
        gaps: dict[str, int] | None = None,
    ) -> int:
        """Return effective available memory outside the hook guard's reserve."""
        try:
            meminfo = {
                name: int(value.split()[0]) * 1024
                for name, value in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line)
            }
            host_swap_free = host_swap_free_bytes(meminfo.get("SwapFree", 0)) if include_swap else 0
            host_ram_available = meminfo["MemAvailable"]
            host_ram_total = meminfo["MemTotal"]
        except (OSError, ValueError, KeyError):
            meminfo = {}
            required_memory = 0
            host_swap_free = host_swap_free_bytes(0) if include_swap else 0
            memory = psutil.virtual_memory()
            host_ram_available, host_ram_total = memory.available, memory.total

        # The hook guard stops substantial process trees below MEMORY_MIN_FREE.
        # Spending that reserve at admission approves work the guard will kill.
        # Swap cannot excuse RAM already below the guard's RAM-only threshold.
        host_reserve = max(minimum_free, int(host_ram_total * reserve_fraction))
        host_gap = host_ram_available - host_reserve
        # Keep the signed margin for the existing rejection log: a clamped
        # zero cannot distinguish which reserve was exhausted or by how much.
        if gaps is not None:
            gaps["host_memory_headroom_bytes"] = host_gap
        if host_gap <= 0:
            return 0

        available = host_gap + host_swap_free
        # Linux can exclude clean ZFS data from MemAvailable even during a
        # crawl. Count only the reclaimable shortfall after checking the real
        # RAM reserve and before applying every cgroup limit below.
        if available < required_memory and sys.platform.startswith("linux"):
            try:
                pc_percent = int(Path("/sys/module/zfs/parameters/zfs_arc_pc_percent").read_text())
                lines = Path("/proc/spl/kstat/zfs/arcstats").read_text().splitlines()[2:]
                arc = {name: int(value) for name, _, value in (line.split() for line in lines)}
                available += min(required_memory - available, zfs_arc_reclaimable_bytes(meminfo, arc, pc_percent))
            except (OSError, KeyError, ValueError):
                # ZFS is optional and some versions omit the eviction counters.
                pass
        for path in cgroup_paths():
            try:
                configured_max = (path / "memory.max").read_text().strip()
                memory_max = None if configured_max == "max" else int(configured_max)
                if respect_high:
                    try:
                        # HTTP should shed work before crossing the cgroup's
                        # reclaim threshold, even when its hard limit is higher.
                        memory_high = int((path / "memory.high").read_text())
                        memory_max = memory_high if memory_max is None else min(memory_max, memory_high)
                    except (OSError, ValueError):
                        pass
                if memory_max is None:
                    continue
                current = int((path / "memory.current").read_text())
                # Match the hook guard: only clean file cache is reclaimable.
                # Dirty/writeback pages need I/O before they can make room for
                # a new capture, especially on a stalled remote filesystem.
                stat = dict(line.split() for line in (path / "memory.stat").read_text().splitlines())
                cache = max(
                    0,
                    int(stat.get("active_file", 0))
                    + int(stat.get("inactive_file", 0))
                    - int(stat.get("file_dirty", 0))
                    - int(stat.get("file_writeback", 0)),
                )
                current = max(0, current - cache)
                swap_room = 0
                if include_swap:
                    swap_max = (path / "memory.swap.max").read_text().strip()
                    swap_current = int((path / "memory.swap.current").read_text())
                    swap_room = host_swap_free if swap_max == "max" else min(host_swap_free, max(0, int(swap_max) - swap_current))
                reserve = max(minimum_free, int(memory_max * reserve_fraction))
                cgroup_gap = memory_max - current + swap_room - reserve
                if gaps is not None:
                    key = "cgroup_memory_headroom_bytes"
                    gaps[key] = min(gaps.get(key, cgroup_gap), cgroup_gap)
                available = min(available, max(0, cgroup_gap))
            except (OSError, ValueError, KeyError):
                continue
        return max(0, available)

    def process_tree_memory(self) -> int | None:
        sample = self.sample_process_tree_memory()
        return sample.total_bytes if sample is not None else None

    def sample_process_tree_memory(self) -> ProcessTreeMemorySample | None:
        """Measure RAM and swap attributable to this runner and its children."""
        # Concurrent crawl threads share the same process tree. Walk its page
        # tables once for overlapping requests. A caller arriving after the
        # walk always needs a fresh measurement, even on an immediate refill.
        requested = time.monotonic()
        with self._sampling:
            if requested >= self._sample_finished:
                self._tree_sample = self._measure_process_tree_memory()
                self._sample_finished = time.monotonic()
            return self._tree_sample

    def _measure_process_tree_memory(self) -> ProcessTreeMemorySample | None:
        started = time.monotonic()
        cpu = time.thread_time()
        # Learn only this runner's process tree. Sibling web/importer processes
        # consume shared headroom, but their growth is not a capture's cost.
        try:
            process = psutil.Process()
            processes = [process, *process.children(recursive=True)]
        except (psutil.Error, OSError):
            return None
        pss_bytes = swap_bytes = rss_fallback_bytes = 0
        for child in processes:
            try:
                if sys.platform.startswith("linux"):
                    # Chrome forks renderers from a common zygote. psutil's
                    # PSS shares resident pages, but its Swap charges every
                    # child for every shared page that Linux paged out.
                    # Read both proportional counts in one page-table walk.
                    try:
                        with open(f"/proc/{child.pid}/smaps_rollup", "rb") as rollup:
                            pss = swap_pss = None
                            for line in rollup:
                                if line.startswith(b"Pss:"):
                                    pss = int(line.split()[1]) * 1024
                                elif line.startswith(b"SwapPss:"):
                                    swap_pss = int(line.split()[1]) * 1024
                        if pss is not None and swap_pss is not None:
                            pss_bytes += pss
                            swap_bytes += swap_pss
                            continue
                    except (FileNotFoundError, ProcessLookupError, PermissionError):
                        # Some processes expose smaps without smaps_rollup.
                        pass
                    try:
                        memory = child.memory_full_info()
                        pss_bytes += memory.pss
                        swap_bytes += memory.swap
                        continue
                    except psutil.AccessDenied:
                        # Restricted /proc access still gets conservative
                        # accounting through the available RSS measurement.
                        pass
                rss_fallback_bytes += child.memory_info().rss
            except (psutil.Error, OSError):
                continue
        sample = ProcessTreeMemorySample(time.time_ns(), pss_bytes, swap_bytes, rss_fallback_bytes)
        # Page-table walks can compete with the browser for CPU. Compare
        # elapsed time to the sampling thread's actual CPU consumption.
        elapsed = time.monotonic() - started
        if elapsed >= 1 or os.environ.get("ARCHIVEBOX_PERF_TRACE") == "1":
            logging.getLogger(__name__).info(
                "PERF_TRACE label=sample_process_tree_memory processes=%d ms=%.1f cpu_ms=%.1f",
                len(processes),
                elapsed * 1000,
                (time.thread_time() - cpu) * 1000,
            )
        return sample

    def observe_stalls(self, source: str, total: int, avg10: float, sampled_at: float, threshold: float) -> bool:
        previous = self._stalls.get(source)
        self._stalls[source] = (total, sampled_at)
        if previous is None:
            return avg10 >= threshold
        previous_total, previous_time = previous
        elapsed = sampled_at - previous_time
        if elapsed <= 0 or total < previous_total:
            return False
        stalled_percent = (total - previous_total) / (elapsed * 1_000_000) * 100
        return avg10 >= threshold and stalled_percent >= threshold

    def observe_cpu_throttling(self, source: str, throttled: int, sampled_at: float, period_usec: int) -> bool:
        previous = self._cpu_throttled.get(source)
        self._cpu_throttled[source] = (throttled, sampled_at)
        if previous is None:
            return False
        elapsed = sampled_at - previous[1]
        throttled_periods = throttled - previous[0]
        # A brief parallel burst can exhaust one period while leaving most
        # CPU capacity unused. Require sustained quota exhaustion, just as
        # CPU PSI requires substantial contention. Count each exhausted period
        # conservatively as entirely lost: throttled_usec sums per-CPU queues
        # and a fractional quota can saturate with little wall-time throttling.
        # Normalize by elapsed time, since nr_periods stops counting while idle
        # and would otherwise label sparse bursts as sustained exhaustion.
        # Historical/reset counters and idle intervals are not fresh pressure.
        return (
            elapsed > 0
            and period_usec > 0
            and throttled_periods >= 0
            and throttled_periods * period_usec / (elapsed * 1_000_000) * 100 >= CPU_SOME_STALL_PERCENT
        )

    def resource_pressure(
        self,
        *,
        required_memory: int | None = None,
        minimum_free: int = 0,
        active_snapshots: int | None = None,
    ) -> str | None:
        # Check capacity on every admission, independently of cached PSI. An
        # idle runner still needs room for its last measured capture; allowing
        # one unconditionally can restart work into an already exhausted host.
        if required_memory is not None:
            available = self.memory_headroom(
                minimum_free=minimum_free,
                required_memory=required_memory,
            )
            if available <= 0 or available < required_memory:
                return f"memory headroom {available} bytes below capture requirement {required_memory} bytes"
        now = time.monotonic()
        # Compare deadlines directly. Subtracting two monotonic timestamps
        # can round the scheduled interval down and keep stale PSI for a cycle.
        if now >= self._checked_at + RESOURCE_RECHECK_SECONDS:
            self._sample_pressure(now)
        # Reuse the measurement, never the decision for a different number of
        # active snapshots. HTTP and diagnostics still see the unfiltered sample.
        if active_snapshots is not None:
            return snapshot_pressure(self._reason, active=active_snapshots, io_full_percent=self._pressure_percent.get("io", 100))
        return self._reason

    def _sample_pressure(self, now: float) -> None:
        self._checked_at = now
        self._pressure_percent = {}
        self.io_stall_diagnostic = ""
        self._io_stalled = False
        self._scoped_cpu_stalled = None
        self._scoped_cpu_waiting = False
        self._cpu_quota_throttling = False
        reasons = []
        # SQLite needs local space even when captures go to a remote volume.
        # Only capture admission consumes these reasons. HTTP and cleanup can
        # keep running while queued work waits for the next pressure sample.
        try:
            free = psutil.disk_usage(str(DATA_DIR)).free
            if free < LOW_DISK_THRESHOLD_GB * 1024**3:
                reasons.append(f"low disk space on {DATA_DIR} ({free} bytes free)")
        except (OSError, psutil.Error):
            pass
        cgroups = cgroup_paths()
        scoped_cpu_path = None
        for index, path in enumerate(cgroups):
            try:
                cpu_stat = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
                # PSI measures waiting, not remaining CPU quota. One runnable
                # task can exhaust a fractional quota with almost no PSI.
                quota, period = (path / "cpu.max").read_text().split()
                period_usec = int(period)
                if self.observe_cpu_throttling(str(path), int(cpu_stat["nr_throttled"]), now, period_usec):
                    self._cpu_quota_throttling = True
                    reasons.append("cpu quota throttling")
                # Private cgroup namespaces also mount their leaf at /. Unlike
                # the actual hierarchy root, a valid non-root scope has cpu.max.
                if index == 0 and period_usec > 0 and (quota == "max" or int(quota) > 0):
                    scoped_cpu_path = path / "cpu.pressure"
            except (OSError, ValueError, KeyError):
                pass
            try:
                current = int((path / "memory.current").read_text())
                for name in ("memory.high", "memory.max"):
                    limit = (path / name).read_text().strip()
                    if limit != "max" and current >= int(limit):
                        reasons.append(f"{name} reached")
            except (OSError, ValueError):
                continue
        for resource, signal, threshold in (
            ("memory", "full", MEMORY_FULL_STALL_PERCENT),
            ("cpu", "some", CPU_SOME_STALL_PERCENT),
            ("io", "full", IO_FULL_STALL_PERCENT),
        ):
            host_pressure = Path(f"/proc/pressure/{resource}")
            scoped_pressure_available = False
            for path in [*[p / f"{resource}.pressure" for p in cgroups], host_pressure]:
                # Ancestors include sibling jobs and unrelated disks. Once the
                # nearest cgroup reports CPU/I/O stalls, broader samples cannot
                # tell whether this capture is waiting. Memory pressure remains
                # shared, and ancestor quotas/limits are checked separately.
                if resource != "memory" and scoped_pressure_available:
                    break
                try:
                    total, avg10 = read_pressure(path, signal)
                    if path == scoped_cpu_path and (total < 0 or not 0 <= avg10 <= 100):
                        continue
                    self._pressure_percent[resource] = max(self._pressure_percent.get(resource, 0), avg10)
                    scoped_pressure_available |= path != host_pressure
                    source = str(path)
                    previous = self._stalls.get(source) if path == scoped_cpu_path or resource == "io" else None
                    stalled = self.observe_stalls(source, total, avg10, now, threshold)
                    # A new worker inherits the cgroup's rolling average, which
                    # may describe a burst that ended before this worker started.
                    if path == scoped_cpu_path and previous is not None and total >= previous[0] and now > previous[1]:
                        self._scoped_cpu_stalled = stalled
                        self._scoped_cpu_waiting = (total - previous[0]) * 100 >= CPU_SOME_STALL_PERCENT * (now - previous[1]) * 1_000_000
                    if stalled:
                        reasons.append(f"{resource} stalls")
                        if resource == "io":
                            self._io_stalled = True
                            scope = (
                                "host" if path == host_pressure else "nearest_cgroup" if path.parent == cgroups[0] else "ancestor_cgroup"
                            )
                            self.io_stall_diagnostic = f"io_psi_scope={scope} io_full_avg10={avg10:.2f}"
                            if previous is not None:
                                self.io_stall_diagnostic += (
                                    f" io_full_delta_us={total - previous[0]} io_full_interval_us={round((now - previous[1]) * 1_000_000)}"
                                )
                except (OSError, ValueError, KeyError, StopIteration):
                    continue
        self._reason = ", ".join(dict.fromkeys(reasons)) or None


resource_admission = ResourceAdmission()
