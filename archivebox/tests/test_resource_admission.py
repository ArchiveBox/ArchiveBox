from archivebox.tests import require
from typing import Any
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from django_machine_process.detect import cgroup_paths
from archivebox.workers import resource_admission as resources
from archivebox.workers.resource_admission import ResourceAdmission, disk_backed_swap_free_bytes


def test_idle_capture_can_progress_during_replay_io_without_admitting_parallel_work():
    # A busy replay process shares io.pressure with the idle capture worker.
    assert resources.snapshot_pressure("io stalls", active=0, io_full_percent=54.72) is None
    assert resources.snapshot_pressure("io stalls", active=1, io_full_percent=54.72) == "io stalls"
    assert resources.snapshot_pressure("io stalls", active=0, io_full_percent=90) == "io stalls"
    for reason in ("memory stalls, io stalls", "cpu quota throttling", "memory headroom 0 bytes", "disk space"):
        assert resources.snapshot_pressure(reason, active=0, io_full_percent=54.72) == reason


def test_cpu_waiting_allows_one_capture_but_does_not_override_resource_limits():
    assert resources.snapshot_pressure("cpu stalls", active=0, io_full_percent=0) is None
    assert resources.snapshot_pressure("cpu stalls", active=1, io_full_percent=0) == "cpu stalls"
    for reason in ("cpu quota throttling", "memory stalls, cpu stalls", "cpu stalls, io stalls"):
        assert resources.snapshot_pressure(reason, active=0, io_full_percent=0) == reason


def test_cpu_and_io_admission_uses_visible_cgroup_pressure():
    admission = ResourceAdmission()
    admission.resource_pressure()
    for resource in ("cpu", "io"):
        scoped_sources = {str(path / f"{resource}.pressure") for path in cgroup_paths()}
        observed_scoped = scoped_sources.intersection(admission._stalls)
        if observed_scoped:
            # Ancestors include unrelated jobs: only the nearest readable
            # cgroup describes whether this capture is actually waiting.
            assert len(observed_scoped) == 1, observed_scoped
            assert f"/proc/pressure/{resource}" not in admission._stalls
        elif Path(f"/proc/pressure/{resource}").is_file():
            assert f"/proc/pressure/{resource}" in admission._stalls
    # Container isolation does not remove shared host memory pressure.
    if Path("/proc/pressure/memory").is_file():
        assert "/proc/pressure/memory" in admission._stalls


def test_cpu_admission_respects_process_affinity():
    admission = ResourceAdmission()
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    assert available is not None and 1 <= require(admission.snapshot_limit(100000)) <= available
    assert admission.snapshot_limit(1) == 1


def test_http_admission_requires_sustained_pressure_and_slow_requests():
    admission = ResourceAdmission()
    # A busy host, a burst of fresh thumbnails, and a single wedged read
    # must all leave ordinary HTTP traffic flowing.
    for now in range(0, 20, 2):
        assert admission.sustained_http_limit(7, slow=1, now=now) is None
    for now in range(20, 30, 2):
        assert admission.sustained_http_limit(7, slow=6, now=now) is None
    assert admission.sustained_http_limit(7, slow=6, now=30) == 7
    assert admission.sustained_http_limit(7, slow=0, now=32) is None
    assert admission.sustained_http_limit(7, slow=6, now=34) is None
    assert admission.sustained_http_limit(None, slow=6, now=36) is None
    assert admission.sustained_http_limit(7, slow=6, now=38) is None
    # Missing samples do not prove the pressure lasted through a gap.
    assert admission.sustained_http_limit(7, slow=6, now=52) is None


def test_http_admission_requires_measured_pressure():
    admission = ResourceAdmission()
    capacity = admission.cpu_capacity()
    for path in cgroup_paths():
        try:
            quota, period = (path / "cpu.max").read_text().split()
            if quota != "max":
                assert capacity <= int(quota) / int(period)
        except (OSError, ValueError, ZeroDivisionError):
            continue
    # Read actual counters: request counts alone are not evidence of overload.
    for workers in (1, 2, 1_000_000):
        limit = admission.http_limit(workers, active=100)
        sample = admission.http_sample
        assert sample is not None
        assert sample["cpu_capacity"] == capacity
        if sample["pressure"]:
            expected = max(2, int(capacity * 8 / workers))
            if sample["memory_headroom_bytes"] == 0:
                expected = min(expected, 101)
            assert limit == expected
            assert (
                sample["memory_headroom_bytes"] == 0
                or (sample["cpu_percent"] or 0) >= 90
                or sample["pressure_percent"].get("cpu", 0) >= resources.CPU_SOME_STALL_PERCENT
                or sample["pressure_percent"].get("io", 0) >= 90
            )
        else:
            assert limit is None


def test_http_admission_prefers_valid_leaf_cpu_stalls_over_busy_host(monkeypatch, tmp_path):
    admission = ResourceAdmission()
    leaf = tmp_path / "leaf"
    leaf.mkdir()
    (leaf / "cpu.stat").write_text("usage_usec 42\nnr_throttled 0\n")
    quota = leaf / "cpu.max"
    quota.write_text("350000 100000")
    pressure = leaf / "cpu.pressure"
    (tmp_path / "cpu.max").write_text("max 100000")
    (tmp_path / "cpu.stat").write_text("usage_usec 1000\nnr_throttled 0\n")
    (tmp_path / "cpu.pressure").write_text("some avg10=99 total=100000000\n")
    monkeypatch.setattr(resources, "cgroup_paths", lambda: [leaf, tmp_path])
    original_read_text = Path.read_text

    def deterministic_read(path, *args, **kwargs):
        if path.is_relative_to("/proc/pressure"):
            raise FileNotFoundError(path)
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deterministic_read)
    monkeypatch.setattr(admission, "cpu_capacity", lambda: 3.5)
    monkeypatch.setattr(admission, "http_memory_headroom", lambda **kwargs: 3 * 1024**3)
    now = 1.0
    monkeypatch.setattr(resources.time, "monotonic", lambda: now)
    cpu = {"host": 100.0, "worker": 2.0, str(leaf): 1.0}
    monkeypatch.setattr(admission, "observe_http_cpu", lambda source, *_: cpu.get(source))

    def limit(psi):
        nonlocal now
        now += 3.0
        pressure.write_text("some " + psi + "\n")
        return admission.http_limit(workers=4, active=6)

    # A fresh web worker must not admit against a cgroup's previous burst
    # before it has evidence of pressure during its own sample interval.
    cpu["host"] = 10.0
    assert limit("avg10=62 total=10000") is None

    # Identical host utilization can either be unrelated CPU work or real
    # app starvation; observe both cumulative and current pressure.
    cpu["host"] = 100.0
    assert limit("avg10=2 total=10000") is None
    assert require(admission.http_sample)["cpu_utilization_percent"]["host"] == 100
    assert limit("avg10=62 total=2110000") == 7
    assert require(admission.http_sample)["limiting_resource"] == "app CPU stalls"
    assert limit("avg10=62 total=2110000") is None
    # Recent wait can corroborate busy-host pressure before the rolling
    # average catches up; a low-utilization host still needs sustained stalls.
    assert limit("avg10=2 total=4210000") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("host CPU utilization")
    cpu["host"] = 10.0
    assert limit("avg10=2 total=6310000") is None
    cpu["host"] = 100.0
    assert limit("avg10=2 total=6310000") is None

    # Worker and quota consumption are independent backstops even with valid
    # PSI showing no CPU waits.
    cpu["worker"] = 95.0
    assert limit("avg10=2 total=6310000") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("worker CPU utilization")
    cpu["worker"], cpu[str(leaf)] = 2.0, 96.0
    assert limit("avg10=2 total=6310000") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("CPU quota CPU utilization")
    cpu[str(leaf)] = 60.0
    (leaf / "cpu.stat").write_text("usage_usec 42\nnr_throttled 18\n")
    assert limit("avg10=2 total=6310000") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("host CPU utilization")
    assert limit("avg10=2 total=6310000") is None
    cpu[str(leaf)] = 1.0

    # Malformed leaf PSI and the actual hierarchy root must not suppress the
    # existing host fallback, even if an ancestor exposes a PSI file.
    assert limit("avg10=NaN total=6400000") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("host CPU utilization")
    assert limit("avg10=2 total=6400000") is None
    assert limit("avg10=2 total=100") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("host CPU utilization")
    assert limit("avg10=2 total=200") is None
    quota.unlink()
    assert limit("avg10=2 total=300") == 7
    assert require(admission.http_sample)["limiting_resource"].startswith("host CPU utilization")


def test_http_cpu_utilization_requires_two_samples_and_respects_fractional_quota():
    admission = ResourceAdmission()
    assert admission.observe_http_cpu("quarter-core", 100, 0.25, 0) is None
    assert admission.observe_http_cpu("quarter-core", 100.4375, 0.25, 2) == 87.5
    assert admission.observe_http_cpu("quarter-core", 100.9375, 0.25, 4) == 100
    assert admission.observe_http_cpu("quarter-core", 100.9375, 0.25, 6) == 0
    assert admission.observe_http_cpu("quarter-core", 0, 0.25, 8) is None
    assert admission.observe_http_cpu("quarter-core", 1, 0.25, 8) is None
    assert admission.observe_http_cpu("host", 100, 4, 8) is None


def test_http_workers_respect_cpu_capacity():
    import math

    admission = ResourceAdmission()
    assert 1 <= admission.http_workers() <= max(1, math.ceil(admission.cpu_capacity()))


def test_http_admission_credits_active_work_but_preserves_real_memory_reserve():
    import psutil

    # Use the real configuration surface in a separate process. A reserve above
    # all physical memory/swap proves admission without creating memory pressure.
    reserve = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    result = subprocess.run(
        [
            "uv",
            "run",
            "python",
            "-c",
            """
from archivebox.config.django import CONFIG
from archivebox.workers.resource_admission import ResourceAdmission
admission = ResourceAdmission()
assert admission.memory_headroom(minimum_free=int(getattr(CONFIG, "MEMORY_MIN_FREE", 0)), include_swap=False, respect_high=True) == 0
assert admission.http_workers() == 1
assert admission.http_limit(1, active=0) == 2
assert admission.http_sample['pressure'] == 'memory reserve reached'
ceiling = max(2, int(admission.cpu_capacity() * 8))
assert admission.http_limit(1, active=3) == min(4, ceiling)
assert admission.http_limit(0, active=3) == min(4, ceiling)
""",
        ],
        env={**os.environ, "MEMORY_MIN_FREE": str(reserve)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_cpu_quota_admission_uses_fresh_throttling_without_sticky_history():
    admission = ResourceAdmission()
    assert not admission.observe_cpu_throttling("capture", 50, 0, 100_000)
    assert admission.observe_cpu_throttling("capture", 70, 2, 100_000)
    assert not admission.observe_cpu_throttling("capture", 70, 4, 100_000)
    assert not admission.observe_cpu_throttling("capture", 0, 6, 100_000)
    assert admission.observe_cpu_throttling("capture", 10, 8, 100_000)
    # Each ancestor has an independent quota/counter, including idle intervals.
    assert not admission.observe_cpu_throttling("parent", 10, 8, 100_000)
    assert admission.observe_cpu_throttling("parent", 30, 10, 100_000)
    assert not admission.observe_cpu_throttling("capture", 10, 10, 100_000)
    assert not admission.observe_cpu_throttling("capture", 10, 10, 100_000)
    # Non-default bandwidth periods must use their actual configured duration.
    assert not admission.observe_cpu_throttling("short-period", 0, 0, 10_000)
    assert admission.observe_cpu_throttling("short-period", 200, 2, 10_000)


def test_brief_cpu_quota_bursts_do_not_starve_admission():
    admission = ResourceAdmission()
    # Cabbage, Oct 28 12:52 UTC: two throttled periods consumed only 12,936us
    # over 2.00049s (0.65%), while CPU usage averaged 1.93 of its 3.5 cores.
    # Counting any throttled period as saturation repeatedly serialized work.
    assert not admission.observe_cpu_throttling("capture", 1738, 546560.26710106, 100_000)
    assert not admission.observe_cpu_throttling("capture", 1740, 546562.267593801, 100_000)
    # Real Linux burst reproduction: sixteen workers use 80ms CPU every two
    # seconds. The kernel reports 3/5 active periods throttled despite average
    # usage of only 0.64 cores of 3.5. Idle time must count toward available CPU.
    assert not admission.observe_cpu_throttling("bursts", 0, 0, 100_000)
    for index in range(1, 11):
        assert not admission.observe_cpu_throttling("bursts", index * 3, index * 2, 100_000)


def test_snapshot_admission_stages_first_capture_then_uses_measured_headroom():
    admission = ResourceAdmission()
    # Exercise the warmup policy with explicit headroom. The integration entry
    # point must also defer under real host PSI, including on busy CI runners.
    assert admission.slots_for_headroom(3, active=0, observed_cost=None, available=1_100_000_000) == 1
    assert admission.slots_for_headroom(3, active=1, observed_cost=None, available=1_100_000_000) == 0
    assert admission.slots_for_headroom(3, active=0, observed_cost=None, available=0) == 0
    assert admission.slots_for_headroom(0, active=0, observed_cost=None, available=1_100_000_000) == 0
    # One observed peak costs 500 MB; only measured space is reserved for
    # each additional in-flight snapshot, with no fixed minimum RAM.
    assert admission.slots_for_headroom(3, active=0, observed_cost=500_000_000, available=1_100_000_000) == 2
    assert admission.slots_for_headroom(3, active=1, observed_cost=500_000_000, available=400_000_000) == 0
    assert admission.slots_for_headroom(3, active=1, observed_cost=500_000_000, available=900_000_000) == 0
    assert admission.slots_for_headroom(3, active=1, observed_cost=500_000_000, available=1_100_000_000) == 1
    # Idle is not permission to exceed an already measured capture cost.
    assert admission.slots_for_headroom(3, active=0, observed_cost=500_000_000, available=0) == 0
    assert admission.slots_for_headroom(3, active=0, observed_cost=500_000_000, available=499_999_999) == 0
    assert admission.slots_for_headroom(3, active=0, observed_cost=500_000_000, available=500_000_000) == 1
    # Headroom from memory_headroom() also includes disk-backed free swap.
    assert admission.slots_for_headroom(3, active=0, observed_cost=500_000_000, available=2_000_000_000) == 3
    assert admission.slots_for_headroom(3, active=0, observed_cost=0, available=1_100_000_000) == 1
    assert admission.additional_snapshot_slots(3, active=1, observed_cost=None) == 0


def test_memory_observation_tracks_a_real_child_process():
    admission = ResourceAdmission()
    before = admission.process_tree_memory()
    assert before is not None
    child = subprocess.Popen(
        [
            "uv",
            "run",
            "python",
            "-c",
            "import sys; allocation = bytearray(64 * 1024 * 1024); allocation[0] = 1; print(len(allocation), flush=True); sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == str(64 * 1024 * 1024)
        during = admission.process_tree_memory()
        assert during is not None
        assert during > before + 32 * 1024 * 1024
        growth = during - before
        # The child already occupies its measured peak. Free headroom of one
        # more peak can admit one more child; charging this allocation again
        # incorrectly serializes the workload.
        assert admission.slots_for_headroom(2, active=1, observed_cost=growth, available=growth, active_memory=growth) == 1
    finally:
        assert child.stdin is not None
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_active_memory_credit_preserves_remaining_peak_reservation():
    admission = ResourceAdmission()
    # Only bytes measured above the isolated capture's idle baseline count.
    # Already-free headroom must still cover its remaining growth and every
    # newly admitted capture's entire peak.
    assert admission.slots_for_headroom(2, 1, 500, 800, active_memory=200) == 1
    assert admission.slots_for_headroom(2, 1, 500, 799, active_memory=200) == 0
    assert admission.slots_for_headroom(2, 1, 500, 500, active_memory=500) == 1
    assert admission.slots_for_headroom(2, 1, 500, 499, active_memory=500) == 0
    # Missing measurements (including overlapping captures) keep the original
    # conservative reservation. Neither bad input nor retained idle memory
    # may create extra headroom for new work.
    assert admission.slots_for_headroom(2, 1, 500, 500, active_memory=None) == 0
    assert admission.slots_for_headroom(2, 1, 500, 999, active_memory=-1) == 0
    assert admission.slots_for_headroom(2, 1, 500, 499, active_memory=1000) == 0
    assert admission.slots_for_headroom(2, 0, 500, 499, active_memory=1000) == 0
    assert admission.slots_for_headroom(3, 2, 500, 1000, active_memory=None) == 0


@pytest.mark.parametrize("page_out", [False, True] if sys.platform.startswith("linux") else [False])
def test_memory_observation_counts_shared_pages_once_on_linux(page_out):
    admission = ResourceAdmission()
    before = admission.process_tree_memory()
    assert before is not None
    size = 128 * 1024 * 1024
    child = subprocess.Popen(
        [
            "uv",
            "run",
            "python",
            "-c",
            """
import mmap
import os
import sys
size = 128 * 1024 * 1024
if sys.argv[1] == "True":
    # Ask Linux to page out this private allocation before fork. With
    # swap disabled the same pages remain resident and still count once.
    allocation = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
    for offset in range(0, size, mmap.PAGESIZE):
        allocation[offset] = 1
    allocation.madvise(21)  # Linux MADV_PAGEOUT
else:
    allocation = bytearray(size)
children = []
for _ in range(2):
    pid = os.fork()
    if pid == 0:
        sys.stdin.read()
        os._exit(0)
    children.append(pid)
print(len(allocation), flush=True)
sys.stdin.read()
for pid in children:
    os.waitpid(pid, 0)
""",
            str(page_out),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == str(size)
        during = admission.process_tree_memory()
        assert during is not None
        growth = during - before
        assert growth > size // 2
        if sys.platform.startswith("linux"):
            # These three real processes share one allocation. Linux PSS and
            # summing RSS differ by two copies, including inside a cgroup.
            assert growth < size * 2, f"Shared allocation counted repeatedly: {growth}"
    finally:
        assert child.stdin is not None
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def test_disk_backed_swap_headroom_excludes_zram_but_keeps_backing_swap():
    swaps = """Filename Type Size Used Priority
/dev/zram0 partition 1000 100 100
/swapfile file 2000 500 -2
/dev/disk-swap partition 4000 1000 -3
"""

    assert disk_backed_swap_free_bytes(swaps, {"zram0", "254:0"}) == 4_500 * 1024


def test_disk_backed_swap_headroom_excludes_zram_device_alias():
    swaps = """Filename Type Size Used Priority
/dev/block/254:0 partition 800 200 100
/swapfile file 500 100 -2
"""

    assert disk_backed_swap_free_bytes(swaps, {"zram0", "254:0"}) == 400 * 1024


def test_idle_snapshot_counts_only_reclaimable_zfs_data():
    # Simultaneous Linux meminfo and OpenZFS samples on two capture hosts.
    # On the first, MemAvailable alone kept an idle worker waiting for minutes.
    memory = {
        "MemTotal": 15_616_960 * 1024,
        "Active(file)": 186_588 * 1024,
        "Inactive(file)": 557_992 * 1024,
        "KReclaimable": 1_401_436 * 1024,
        "SReclaimable": 1_401_436 * 1024,
    }
    arc = {
        "memory_all_bytes": 15_991_767_040,
        "size": 4_440_311_440,
        "c_min": 499_742_720,
        "c_max": 14_918_025_216,
        "mru_evictable_data": 884_140_544,
        "mfu_evictable_data": 1_324_226_048,
    }
    extra = resources.zfs_arc_reclaimable_bytes(memory, arc, 300)
    assert extra == 2_152_961_740
    headroom = (2_041_692 - 524_288) * 1024
    cost = 1_959_986_176
    assert ResourceAdmission.slots_for_headroom(4, 0, cost, headroom) == 0
    assert ResourceAdmission.slots_for_headroom(4, 0, cost, headroom + extra) == 1

    # The page cache on the second host protects its entire ARC from reclaim.
    assert (
        resources.zfs_arc_reclaimable_bytes(
            {
                "MemTotal": 15_729_664 * 1024,
                "Active(file)": 279_512 * 1024,
                "Inactive(file)": 314_008 * 1024,
                "KReclaimable": 711_084 * 1024,
                "SReclaimable": 711_084 * 1024,
            },
            {
                "memory_all_bytes": 16_107_175_936,
                "size": 1_723_620_320,
                "c_min": 503_349_248,
                "c_max": 15_033_434_112,
                "mru_evictable_data": 286_316_544,
                "mfu_evictable_data": 756_054_528,
            },
            300,
        )
        == 0
    )
    assert resources.zfs_arc_reclaimable_bytes(memory, arc, 0) == 884_140_544 + 1_324_226_048
    assert resources.zfs_arc_reclaimable_bytes(memory, arc | {"c_min": arc["size"]}, 0) == 0
    assert resources.zfs_arc_reclaimable_bytes(memory | {"MemTotal": 1024**3}, arc, 300) == 0
    assert resources.zfs_arc_reclaimable_bytes(memory | {"KReclaimable": memory["SReclaimable"] + extra}, arc, 300) == 0


def test_memory_stall_counter_recovers_without_resetting_monitor():
    # Real kernel PSI units: cumulative microseconds and ten-second average.
    # Decision samples exercise the policy, not simulated hooks/processes.
    admission = ResourceAdmission()
    assert admission.observe_stalls("host", 100, 0.0, 0.0, 10.0) is False
    assert admission.observe_stalls("host", 400100, 20.0, 2.0, 10.0) is True
    assert admission.observe_stalls("host", 400100, 20.0, 4.0, 10.0) is False
    assert admission.observe_stalls("new-cgroup", 900, 20.0, 0.0, 10.0) is True
    assert admission.observe_stalls("new-cgroup", 900, 20.0, 2.0, 10.0) is False


def test_transient_and_low_memory_stalls_do_not_starve_admission():
    admission = ResourceAdmission()
    for sample in range(20):
        assert admission.observe_stalls("host", sample * 2600, 0.13, sample * 2.0, 10.0) is False
    # One large interval alone is not sustained pressure; the rolling average
    # must agree before deferring work.
    assert admission.observe_stalls("host", 1_000_000, 0.13, 40.0, 10.0) is False


def test_cpu_and_io_pressure_counters_recover_independently():
    admission = ResourceAdmission()
    # Actual Cabbage CPU samples (Oct 12 02:26 UTC). Memory PSI was zero;
    # the old admission check missed this sustained runnable CPU contention.
    assert admission.observe_stalls("cpu", 71414359784, 61.46, 0.0, 50.0)
    assert admission.observe_stalls("cpu", 71415840067, 63.19, 2.02, 50.0)
    assert admission.observe_stalls("cpu", 71417391396, 65.69, 4.03, 50.0)
    assert not admission.observe_stalls("memory", 8062503, 0.0, 4.03, 10.0)
    assert admission.observe_stalls("io", 11813206354, 11.49, 4.03, 10.0)
    # A stale rolling average must not hold admission after current stalls stop.
    assert not admission.observe_stalls("cpu", 71417391396, 65.69, 6.03, 50.0)
    assert not admission.observe_stalls("io", 11813206354, 11.49, 6.03, 10.0)
    # Distinct cgroups have independent counters; reset counters are not load.
    assert not admission.observe_stalls("cpu", 1, 65.69, 8.03, 50.0)
    assert not admission.observe_stalls("other-cpu", 42, 49.0, 8.03, 50.0)


def test_auto_admission_grows_gradually_and_backs_off_without_canceling_work():
    admission = ResourceAdmission()
    assert admission.snapshot_limit(0) == admission.snapshot_limit(100000)
    assert admission.concurrency_limit(4, pressure=False, now=0) == 2
    assert admission.concurrency_limit(4, pressure=False, now=5) == 2
    assert admission.concurrency_limit(4, pressure=False, now=10) == 3
    assert admission.concurrency_limit(4, pressure=True, now=11) == 1
    assert admission.concurrency_limit(4, pressure=False, now=15) == 1
    assert admission.concurrency_limit(4, pressure=False, now=21) == 2
    assert admission.concurrency_limit(1, pressure=False, now=40) == 1


def test_smaller_crawl_does_not_throttle_other_crawls_on_the_same_runner():
    admission = ResourceAdmission()
    # A real stall on the CI host must block all parallel starts. Test how
    # two crawls share the learned limit when both fit in available memory.
    cost = 1024 * 1024
    available = 8 * cost
    slots = admission.slots_for_headroom(8, active=1, observed_cost=cost, available=available)
    assert admission.refill_slots(8, 1, slots, now=0, initial=8) == (8, 7)
    slots = admission.slots_for_headroom(4, active=4, observed_cost=cost, available=available)
    assert admission.refill_slots(4, 4, slots, now=1) == (4, 0)
    slots = admission.slots_for_headroom(8, active=4, observed_cost=cost, available=available)
    assert admission.refill_slots(8, 4, slots, now=2) == (8, 4)


def test_memory_limited_refills_do_not_accumulate_parallel_starts():
    import psutil

    admission = ResourceAdmission()
    # Reserve the entire host for the running capture. A refill must not
    # learn that parallel work fits when no second capture can start.
    cost = psutil.virtual_memory().total + psutil.swap_memory().total
    assert admission.additional_snapshot_slots(3, active=1, observed_cost=cost) == 0
    assert admission._concurrency == 1

    # A limit learned before the capture grew must also come back down.
    admission = ResourceAdmission()
    assert admission.concurrency_limit(3, pressure=False, now=0) == 2
    assert admission.concurrency_limit(3, pressure=False, now=10) == 3
    assert admission.additional_snapshot_slots(3, active=1, observed_cost=cost) == 0
    assert admission._concurrency == 1


def test_growth_clock_advances_only_when_the_limit_grows():
    admission = ResourceAdmission()
    # A busy capture can leave room for only itself across many refills.
    # As soon as memory returns, try one more before growing again.
    for now in range(0, 60, 2):
        assert admission.concurrency_limit(1, pressure=False, now=now) == 1
    assert admission.concurrency_limit(3, pressure=False, now=59) == 2
    assert admission.concurrency_limit(3, pressure=False, now=60) == 2
    assert admission.concurrency_limit(3, pressure=False, now=69) == 3


def test_first_io_stall_prevents_initial_plugin_burst():
    admission = ResourceAdmission()
    assert admission.concurrency_limit(6, pressure=True, partial_pressure=True, now=0, initial=12) == 1
    assert admission.concurrency_limit(6, pressure=False, now=10, initial=12) == 2


def test_plugin_concurrency_respects_snapshot_ceiling_and_pressure():
    admission = ResourceAdmission()
    assert admission.concurrency_limit(6, pressure=False, now=0, initial=12) == 6
    assert admission.concurrency_limit(6, pressure=True, now=1, initial=12) == 3
    assert admission.concurrency_limit(6, pressure=False, now=2, initial=12) == 3
    assert admission.concurrency_limit(6, pressure=False, now=11, initial=12) == 4


def test_memory_observation_ignores_reclaimable_page_cache_of_written_files(tmp_path):
    # Captures write hundreds of MB of output files. Their page cache is
    # reclaimable, so it must not be charged as per-snapshot memory cost.
    admission = ResourceAdmission()
    before = admission.process_tree_memory()
    assert before is not None
    output = tmp_path / "capture-output.bin"
    with output.open("wb") as file:
        for _ in range(256):
            file.write(os.urandom(1024 * 1024))
        file.flush()
        os.fsync(file.fileno())
    during = admission.process_tree_memory()
    assert during is not None
    assert output.stat().st_size == 256 * 1024 * 1024
    assert during - before < 128 * 1024 * 1024, f"Page cache counted as capture memory: {during - before}"


def test_memory_observation_excludes_other_process_trees_from_capture_cost():
    # The observer is a sibling of a real allocating subprocess, like the
    # runner and an independently invoked importer sharing one container.
    observer = subprocess.Popen(
        [
            "uv",
            "run",
            "python",
            "-c",
            """
import json
import os
import sys
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "archivebox.core.settings")
import django
django.setup()
from django_machine_process.detect import cgroup_paths
from archivebox.workers.resource_admission import ResourceAdmission
admission = ResourceAdmission()
print(json.dumps(admission.process_tree_memory()), flush=True)
sys.stdin.readline()
print(json.dumps(admission.process_tree_memory()), flush=True)
""",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    allocator = None
    try:
        assert observer.stdout is not None and observer.stdin is not None
        before = json.loads(observer.stdout.readline())
        allocator = subprocess.Popen(
            [
                "uv",
                "run",
                "python",
                "-c",
                "import sys; allocation = bytearray(256 * 1024 * 1024); print(len(allocation), flush=True); sys.stdin.read()",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert allocator.stdout is not None
        assert allocator.stdout.readline().strip() == str(256 * 1024 * 1024)
        observer.stdin.write("\n")
        observer.stdin.flush()
        after = json.loads(observer.stdout.readline())
        assert observer.wait(timeout=20) == 0
        assert after - before < 128 * 1024 * 1024, "Sibling memory charged to capture cost"
    finally:
        assert observer.stdin is not None
        observer.stdin.close()
        if observer.poll() is None:
            observer.kill()
            observer.wait(timeout=10)
        if allocator is not None:
            assert allocator.stdin is not None
            allocator.stdin.close()
            assert allocator.wait(timeout=10) == 0


def test_admission_rejects_an_explicit_requirement_larger_than_total_memory():
    import psutil

    admission = ResourceAdmission()
    # This requirement exceeds the actual machine's entire RAM and swap;
    # no allocation, fake pressure source, or modified host limit is needed.
    cost = psutil.virtual_memory().total + psutil.swap_memory().total + 1
    assert "memory headroom" in require(admission.resource_pressure(required_memory=cost))


def test_an_idle_capture_can_remeasure_when_the_previous_peak_no_longer_fits(monkeypatch):
    admission = ResourceAdmission()
    peak = 4_576_567_296
    ample = 2 * 1024**3
    assert admission.slots_for_headroom(3, active=0, observed_cost=peak, available=ample - 1) == 0
    assert admission.slots_for_headroom(3, active=0, observed_cost=peak, available=ample) == 1
    assert admission.slots_for_headroom(3, active=1, observed_cost=peak, available=ample) == 0
    assert admission.slots_for_headroom(0, active=0, observed_cost=peak, available=ample) == 0

    monkeypatch.setattr(admission, "memory_headroom", lambda **kwargs: ample)
    monkeypatch.setattr(admission, "resource_pressure", lambda: "I/O stalls")
    assert admission.additional_snapshot_slots(3, active=0, observed_cost=peak) == 0


def test_memory_headroom_records_signed_gaps_without_extra_reads(monkeypatch, tmp_path):
    admission = ResourceAdmission()
    mib = 1024**2
    meminfo = Path("/proc/meminfo")
    parent, leaf = tmp_path, tmp_path / "leaf"
    readings = {
        meminfo: "MemTotal: 102400 kB\nMemAvailable: 25600 kB\n",
        leaf / "memory.max": str(90 * mib),
        leaf / "memory.high": str(60 * mib),
        leaf / "memory.current": str(64 * mib),
        leaf / "memory.stat": f"active_file {6 * mib}\ninactive_file {6 * mib}\nfile_dirty {3 * mib}\nfile_writeback {mib}\n",
        parent / "memory.max": str(80 * mib),
        parent / "memory.high": "max",
        parent / "memory.current": str(78 * mib),
        parent / "memory.stat": "",
    }
    reads = []

    def read(path):
        reads.append(path)
        return readings[path]

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(resources, "cgroup_paths", lambda: [leaf, parent])
    kwargs: dict[str, Any] = {"minimum_free": 4 * mib, "include_swap": False, "respect_high": True, "reserve_fraction": 0.1}
    for host_available, expected, gaps in (
        (25, 0, {"host_memory_headroom_bytes": 15 * mib, "cgroup_memory_headroom_bytes": -6 * mib}),
        (8, 0, {"host_memory_headroom_bytes": -2 * mib}),
    ):
        readings[meminfo] = f"MemTotal: 102400 kB\nMemAvailable: {host_available * 1024} kB\n"
        reads.clear()
        assert admission.memory_headroom(**kwargs) == expected
        original_reads = reads.copy()
        reads.clear()
        measured = {}
        assert admission.memory_headroom(**kwargs, gaps=measured) == expected
        assert measured == gaps
        assert reads == original_reads
        if host_available == 8:
            assert reads == [meminfo]

    readings[meminfo] = "MemTotal: 102400 kB\nMemAvailable: 25600 kB\n"
    readings[leaf / "memory.current"] = str(48 * mib)
    readings[parent / "memory.current"] = str(60 * mib)
    measured = {}
    assert admission.memory_headroom(**kwargs, gaps=measured) == 12 * mib
    assert measured == {"host_memory_headroom_bytes": 15 * mib, "cgroup_memory_headroom_bytes": 12 * mib}


def test_snapshot_admission_preserves_the_real_hook_memory_reserve():
    import psutil

    admission = ResourceAdmission()
    # The guard requires physical RAM even if swap is available.
    reserve = psutil.virtual_memory().total + 1
    # The same configured reserve must reject warmup and measured parallel
    # work. No allocation or synthetic memory readings are needed to prove it.
    assert admission.memory_headroom(minimum_free=reserve) == 0
    assert admission.memory_headroom(minimum_free=reserve, required_memory=1024**3) == 0
    assert admission.additional_snapshot_slots(2, active=0, observed_cost=None, minimum_free=reserve) == 0
    assert admission.additional_snapshot_slots(2, active=1, observed_cost=1, minimum_free=reserve) == 0
    assert "memory headroom" in require(admission.resource_pressure(required_memory=0, minimum_free=reserve))


def test_parallel_capture_leaves_the_same_memory_reserve_as_http(monkeypatch):
    from archivebox.config.django import CONFIG

    admission = ResourceAdmission()
    admission._concurrency = 3
    minimum_web_free = 512 * 1024**2
    monkeypatch.setattr(CONFIG, "MEMORY_MIN_FREE", minimum_web_free)
    monkeypatch.setattr(admission, "resource_pressure", lambda: None)
    samples = []
    protected = 1_188_000_000

    def headroom(**kwargs):
        samples.append(kwargs)
        return protected if kwargs.get("reserve_fraction") else 2_325_680_128

    monkeypatch.setattr(admission, "memory_headroom", headroom)
    # The production sample had enough unreserved bytes to start a third
    # capture, but not enough once the same reserve as HTTP is subtracted.
    observed = 1_233_017_514
    active_memory = 1_496_676_352
    assert admission.slots_for_headroom(3, 2, observed, 2_325_680_128, active_memory=active_memory) == 1
    assert admission.additional_snapshot_slots(3, 2, observed, active_memory=active_memory) == 0
    assert samples[-1] == {
        "minimum_free": minimum_web_free,
        "required_memory": 3 * observed - active_memory,
        "include_swap": False,
        "respect_high": True,
        "reserve_fraction": 0.1,
        "gaps": None,
    }

    # There is still an idle first slot, and another capture can run when
    # the measured cost fits without using the web reserve.
    assert admission.additional_snapshot_slots(3, 0, observed) == 1
    protected = 2_325_680_128
    assert admission.additional_snapshot_slots(3, 2, observed, active_memory=active_memory) == 1


def test_partial_io_stalls_block_parallel_starts_without_restarting_recovery():
    admission = ResourceAdmission()
    assert admission.concurrency_limit(4, pressure=False, now=0) == 2
    assert admission.concurrency_limit(4, pressure=False, now=10) == 3
    # Repeated checks during a long stall still allow at most one capture.
    for now in range(12, 32, 2):
        assert admission.concurrency_limit(4, pressure=True, partial_pressure=True, now=now) == 1
    assert admission.concurrency_limit(4, pressure=False, now=32) == 2
    assert admission.concurrency_limit(4, pressure=False, now=34) == 2
    # A subsequent partial stall must not erase the full-pressure cooldown.
    assert admission.concurrency_limit(4, pressure=True, now=35) == 1
    assert admission.concurrency_limit(4, pressure=True, partial_pressure=True, now=37) == 1
    assert admission.concurrency_limit(4, pressure=False, now=39) == 1
    assert admission.concurrency_limit(4, pressure=False, now=45) == 2
