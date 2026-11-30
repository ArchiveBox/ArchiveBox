"""Measured resource pressure and memory headroom for capture and HTTP admission."""

import math
import logging
import os
import re
import stat
import sys
import time
from pathlib import Path

import psutil

from archivebox.machine.detect import cgroup_paths


RESOURCE_RECHECK_SECONDS = 2.0
# Scheduling policy, not a minimum-RAM claim: stop increasing extraction
# load when all non-idle work loses at least one second out of ten to memory
# stalls. Require both recent and rolling pressure so transient reclaim does
# not indefinitely starve otherwise viable work on small hosts.
MEMORY_FULL_STALL_PERCENT = 10.0
IO_FULL_STALL_PERCENT = 10.0
# CPU has no system-wide "full" signal: use runnable work waiting for CPU.
# Ordinary runnable competition is expected; defer new work when it occupies
# at least half of both the recent interval and the rolling ten-second window.
CPU_SOME_STALL_PERCENT = 50.0
ZRAM_DEVICE_NAME = re.compile(r"zram\d+")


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
        return psutil.swap_memory().free
    try:
        swaps = Path("/proc/swaps").read_text()
    except OSError:
        # If Linux swap sources cannot be classified, fail closed rather than
        # treating potentially RAM-backed zram capacity as extra headroom.
        return 0
    disk_free = disk_backed_swap_free_bytes(swaps, zram_swap_identifiers())
    return min(max(0, meminfo_swap_free), disk_free)


class ResourceAdmission:
    def __init__(self):
        self._stalls: dict[str, tuple[int, float]] = {}
        self._cpu_throttled: dict[str, tuple[int, float]] = {}
        self._checked_at = float("-inf")
        self._reason: str | None = None
        self._pressure_percent: dict[str, float] = {}
        self.http_sample: dict | None = None
        self.observed_snapshot_cost: int | None = None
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

    def http_limit(self, workers: int, active: int) -> int:
        from archivebox.config.django import CONFIG

        workers = max(1, workers)
        # Preserve fractional quotas before converting CPU capacity into
        # requests: a quarter-core container must not receive a full-core budget.
        cpu_capacity = self.cpu_capacity()
        cpu_limit = int(cpu_capacity * 8 / workers)
        pressure = self.resource_pressure()
        if pressure:
            cpu_limit //= 2
        # HTTP latency cannot rely on paging to disk. Preserve the same RAM
        # reserve used by captures, but do not spend their optional swap budget.
        headroom = self.memory_headroom(minimum_free=int(getattr(CONFIG, "MEMORY_MIN_FREE", 0)), include_swap=False, respect_high=True)
        # 32 MiB is an admission allowance for each additional request, not a
        # measured peak or a memory guarantee. Free headroom already excludes
        # resident requests, so credit active work instead of charging it twice.
        memory_limit = max(0, active) + headroom // workers // (32 * 1024 * 1024)
        # A tiny container still needs one request to make progress; avoid a
        # larger fixed floor that would defeat its actual resource limits.
        limit = max(1, min(cpu_limit, memory_limit))
        # Publish one completed sample for HTTP diagnostics. Rejected requests
        # must never trigger /proc, cgroup, psutil or database measurements.
        self.http_sample = {
            "sampled_at": time.monotonic(),
            "limit": limit,
            "workers": workers,
            "cpu_capacity": cpu_capacity,
            "cpu_limit": max(1, cpu_limit),
            "memory_limit": max(1, memory_limit),
            "memory_headroom_bytes": headroom,
            "pressure": pressure,
            "pressure_percent": dict(self._pressure_percent),
            "limiting_resource": "memory headroom" if memory_limit < cpu_limit else ("resource pressure" if pressure else "CPU capacity"),
        }
        return limit

    def concurrency_limit(self, ceiling: int, *, pressure: bool, now: float) -> int:
        if pressure:
            self._concurrency = max(1, self._concurrency // 2)
            self._last_growth = now
        elif now - self._last_growth >= 10:
            self._concurrency = min(ceiling, self._concurrency + 1)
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
    ) -> int:
        pressure = self.resource_pressure()
        headroom = self.memory_headroom(minimum_free=minimum_free)
        if pressure or headroom <= 0:
            self.concurrency_limit(configured, pressure=True, now=time.monotonic())
            # Active captures also reset recovery; idle-only runner logging
            # otherwise hides the measured reason for later serial admission.
            logging.getLogger(__name__).warning(
                "Capture admission deferred for crawl %s: %s (active=%s slots=0 adaptive=%s)",
                crawl_id,
                pressure or f"memory headroom {headroom} bytes",
                active,
                self._concurrency,
            )
            return 0
        if not observed_cost:
            # Stage one complete real capture before spending memory on parallel
            # hook trees. Even this warmup must wait for resource pressure to clear.
            return self.slots_for_headroom(configured, active, observed_cost, headroom)
        previous_limit = self._concurrency
        ceiling = self.concurrency_limit(configured, pressure=False, now=time.monotonic())
        slots = self.slots_for_headroom(ceiling, active, observed_cost, headroom, active_memory=active_memory)
        if ceiling != previous_limit or slots < max(0, configured - active):
            logging.getLogger(__name__).info(
                "Snapshot admission decision: configured=%s adaptive=%s active=%s slots=%s observed_cost=%s available=%s active_memory=%s pressure=%s",
                configured,
                ceiling,
                active,
                slots,
                observed_cost,
                headroom,
                active_memory,
                pressure or "none",
            )
        return slots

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
            slots = min(slots, unpromised // observed_cost)
        return slots

    def memory_headroom(self, *, minimum_free: int = 0, include_swap: bool = True, respect_high: bool = False) -> int:
        """Return effective available memory outside the hook guard's reserve."""
        try:
            meminfo = {
                name: int(value.split()[0]) * 1024
                for name, value in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line)
            }
            host_swap_free = host_swap_free_bytes(meminfo.get("SwapFree", 0)) if include_swap else 0
            host_ram_available = meminfo["MemAvailable"]
        except (OSError, ValueError, KeyError):
            host_swap_free = 0 if sys.platform.startswith("linux") or not include_swap else psutil.swap_memory().free
            host_ram_available = psutil.virtual_memory().available

        # The hook guard stops substantial process trees below MEMORY_MIN_FREE.
        # Spending that reserve at admission approves work the guard will kill.
        # Swap cannot excuse RAM already below the guard's RAM-only threshold.
        if host_ram_available <= minimum_free:
            return 0
        host_available = host_ram_available + host_swap_free

        available = host_available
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
                available = min(available, max(0, memory_max - current) + swap_room)
            except (OSError, ValueError, KeyError):
                continue
        return max(0, available - minimum_free)

    def process_tree_memory(self) -> int | None:
        """Measure RAM and swap attributable to this runner and its children."""
        # Learn only this runner's process tree. Sibling web/importer processes
        # consume shared headroom, but their growth is not a capture's cost.
        try:
            process = psutil.Process()
            processes = [process, *process.children(recursive=True)]
        except (psutil.Error, OSError):
            return None
        used_bytes = 0
        for child in processes:
            try:
                if sys.platform.startswith("linux"):
                    try:
                        memory = child.memory_full_info()
                        # Chrome's processes share substantial resident
                        # memory. RSS charges those pages once per process
                        # and can falsely serialize captures on an idle host.
                        used_bytes += memory.pss + memory.swap
                        continue
                    except psutil.AccessDenied:
                        # Restricted /proc access still gets conservative
                        # accounting through the available RSS measurement.
                        pass
                used_bytes += child.memory_info().rss
            except (psutil.Error, OSError):
                continue
        return used_bytes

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

    def resource_pressure(self, *, required_memory: int | None = None, minimum_free: int = 0) -> str | None:
        # Check capacity on every admission, independently of cached PSI. An
        # idle runner still needs room for its last measured capture; allowing
        # one unconditionally can restart work into an already exhausted host.
        if required_memory is not None:
            available = self.memory_headroom(minimum_free=minimum_free)
            if available <= 0 or available < required_memory:
                return f"memory headroom {available} bytes below capture requirement {required_memory} bytes"
        now = time.monotonic()
        if now - self._checked_at < RESOURCE_RECHECK_SECONDS:
            return self._reason
        self._checked_at = now
        self._pressure_percent = {}
        reasons = []
        cgroups = cgroup_paths()
        for path in cgroups:
            try:
                cpu_stat = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
                # PSI measures waiting, not remaining CPU quota. One runnable
                # task can exhaust a fractional quota with almost no PSI.
                _, period_usec = (path / "cpu.max").read_text().split()
                if self.observe_cpu_throttling(str(path), int(cpu_stat["nr_throttled"]), now, int(period_usec)):
                    reasons.append("cpu quota throttling")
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
                # Other containers or disks can stall without delaying this
                # cgroup. Host memory pressure remains shared physical pressure.
                if path == host_pressure and resource != "memory" and scoped_pressure_available:
                    continue
                try:
                    line = next(line for line in path.read_text().splitlines() if line.startswith(f"{signal} "))
                    fields = dict(field.split("=", 1) for field in line.split()[1:])
                    total, avg10 = int(fields["total"]), float(fields["avg10"])
                    self._pressure_percent[resource] = max(self._pressure_percent.get(resource, 0), avg10)
                    scoped_pressure_available |= path != host_pressure
                    if self.observe_stalls(str(path), total, avg10, now, threshold):
                        reasons.append(f"{resource} stalls")
                except (OSError, ValueError, KeyError, StopIteration):
                    continue
        self._reason = ", ".join(dict.fromkeys(reasons)) or None
        return self._reason


resource_admission = ResourceAdmission()
