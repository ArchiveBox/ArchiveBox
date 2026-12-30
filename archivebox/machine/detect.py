import os
import math
import socket
import shutil
import urllib.request
from ipaddress import IPv4Address, ip_address
from typing import Any
from pathlib import Path
import subprocess
import platform
import tempfile
import time
from datetime import datetime

import psutil
import machineid  # https://github.com/keygen-sh/py-machineid

from rich import print

PACKAGE_DIR = Path(__file__).parent
DATA_DIR = Path(os.getcwd()).resolve()
LOW_DISK_THRESHOLD_GB = 1.0
_host_cpu_sample: dict[str, Any] | None = None


def cgroup_paths() -> list[Path]:
    root = Path("/sys/fs/cgroup")
    paths = [root]
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                current = root / line[3:].lstrip("/")
                if current.is_dir() and current.is_relative_to(root):
                    paths = [current, *[parent for parent in current.parents if parent.is_relative_to(root)]]
                break
    except OSError:
        pass
    return paths


def cpu_load_percent(load: float, capacity: float) -> float:
    # One runnable task per available core is 100%. Keep fractional quotas
    # and excess demand intact until the UI rounds the displayed percentage.
    return 100 * load / capacity


def _cpu_stats(previous: dict[str, Any] | None) -> dict[str, Any]:
    from archivebox.workers.resource_admission import resource_admission

    stats: dict[str, Any] = {"sampled_at": time.time(), "cpu_capacity": resource_admission.cpu_capacity(), "load_avg": None}
    group = cgroup_paths()[0]
    # A private cgroup namespace can mount its own group at /. cpu.max
    # distinguishes it from the host root even with an unlimited quota.
    if not (group / "cpu.max").exists():
        from archivebox.config.paths import IN_DOCKER

        if not (IN_DOCKER or Path("/.dockerenv").exists() or Path("/run/.containerenv").exists() or group != Path("/sys/fs/cgroup")):
            stats["load_avg"] = list(psutil.getloadavg())
        return stats

    # Linux loadavg is host-wide. Read only this group's counters. Parent
    # limits constrain capacity, but parent usage would include siblings.
    # Throttled time estimates demand beyond quota, not a runnable task count.
    try:
        counters = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
        stats["usage_usec"] = int(counters["usage_usec"])
        stats["throttled_usec"] = int(counters["throttled_usec"])
    except (OSError, KeyError, ValueError):
        return stats
    if not previous or "throttled_usec" not in previous:
        return stats
    seconds = stats["sampled_at"] - previous["sampled_at"]
    used = stats["usage_usec"] - previous["usage_usec"]
    throttled = stats["throttled_usec"] - previous["throttled_usec"]
    if seconds <= 0 or min(used, throttled) < 0:
        return stats
    # Reuse the existing sample intervals. Heartbeats and UI refreshes can
    # be irregular, so weight each average by elapsed time, not poll count.
    load = (used + throttled) / (seconds * 1_000_000)
    averages = previous["load_avg"] or [load] * 3
    stats["load_avg"] = [load + (old - load) * math.exp(-seconds / window) for old, window in zip(averages, (60, 300, 900))]
    return stats


def _disk_io(data_dir: Path, stats: dict[str, Any], previous: dict[str, Any] | None) -> None:
    # Read the mount table once. Never resolve, open or benchmark archive/
    # here: it can be a separate remote mount that is already stalling.
    mounts = sorted(psutil.disk_partitions(all=True), key=lambda p: len(p.mountpoint), reverse=True)
    path = data_dir.absolute()
    mount = next((p for p in mounts if path.is_relative_to(p.mountpoint)), None)
    archive = next((p for p in mounts if (path / "archive").is_relative_to(p.mountpoint)), None)
    # Mount sources can contain credentials. Only expose local device names,
    # never remote URLs, mount options or Docker's backing directories.
    device = mount.device if mount and mount.device.startswith("/dev/") else None
    disk = psutil.disk_io_counters(perdisk=True).get(device.removeprefix("/dev/")) if device else None
    measured = device if disk else None
    if disk is None:
        # Overlay, network mounts and virtual volumes often have no matching
        # block counters. Host totals cannot diagnose a particular mount.
        disk = psutil.disk_io_counters()
    if disk is None:
        return

    # The shared sample survives a change of HTTP worker between polls.
    # A remount or counter reset starts a new interval.
    current = stats["io_sample"] = {
        "device": measured,
        "operations": disk.read_count + disk.write_count,
        "bytes": disk.read_bytes + disk.write_bytes,
        "io_ms": disk.read_time + disk.write_time,
        "busy_ms": getattr(disk, "busy_time", None) if measured else None,
    }
    last = (previous or {}).get("io_sample")
    if not previous or not last or last["device"] != measured:
        return
    seconds = stats["sampled_at"] - previous["sampled_at"]
    operations = current["operations"] - last["operations"]
    transferred = current["bytes"] - last["bytes"]
    io_ms = current["io_ms"] - last["io_ms"]
    if seconds <= 0 or min(operations, transferred, io_ms) < 0:
        return
    busy = None
    if current["busy_ms"] is not None and last["busy_ms"] is not None:
        busy = min(100, max(0, (current["busy_ms"] - last["busy_ms"]) / (seconds * 1000) * 100))
    stats["io"] = {
        "path": str(path),
        "mountpoint": mount.mountpoint if mount else None,
        "filesystem": mount.fstype if mount else None,
        "device": measured,
        "mount_device": device,
        "archive": {
            "mountpoint": archive.mountpoint,
            "filesystem": archive.fstype,
            "device": archive.device if archive.device.startswith("/dev/") else None,
        }
        if archive and archive != mount
        else None,
        "operations_per_second": round(operations / seconds),
        "bytes_per_second": round(transferred / seconds),
        "mean_io_ms": round(io_ms / operations, 2) if operations else None,
        "busy_percent": round(busy, 1) if busy is not None else None,
    }


def get_live_system_stats(data_dir: Path, *, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cheap OS counters for the background progress sampler, never a request probe.

    No process walk, subprocess, archive traversal, blocking CPU sample, or writes.
    I/O rates are deltas between samples; their first observation is unknown.
    Host counters are labelled as such; container RAM headroom is also reported.
    """
    sampled_at = time.time()
    stats: dict[str, Any] = {"sampled_at": sampled_at, "io": None}
    try:
        stats.update(_cpu_stats(previous), cpu_count=psutil.cpu_count())
        if stats["load_avg"] is not None:
            stats["cpu_percent"] = cpu_load_percent(stats["load_avg"][0], stats["cpu_capacity"])
    except (OSError, AttributeError):
        pass
    try:
        memory = psutil.virtual_memory()
        stats.update(memory_available_bytes=memory.available, memory_total_bytes=memory.total)
        for path in cgroup_paths():
            try:
                limit = int((path / "memory.max").read_text())
                used = int((path / "memory.current").read_text())
                if limit < memory.total:
                    stats["container_memory_limit_bytes"] = min(limit, stats.get("container_memory_limit_bytes", limit))
                    stats["container_memory_available_bytes"] = min(
                        max(0, limit - used),
                        stats.get("container_memory_available_bytes", limit),
                    )
            except (OSError, ValueError):
                continue
    except (OSError, psutil.Error):
        pass
    try:
        swap = psutil.swap_memory()
        stats.update(swap_total_bytes=swap.total, swap_free_bytes=swap.free)
    except (OSError, psutil.Error):
        pass
    try:
        usage = psutil.disk_usage(str(data_dir))
        stats.update(disk_free_bytes=usage.free, disk_total_bytes=usage.total)
    except (OSError, psutil.Error):
        pass
    try:
        _disk_io(data_dir, stats, previous)
    except (OSError, psutil.Error):
        pass

    return stats


def _run_abxpkg_host_binary(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    # EnvProvider can only load binaries on this PATH. Avoid loading the
    # package-provider stack and resolving all plugin config for absent tools.
    if shutil.which(name) is None:
        raise FileNotFoundError(name)
    from abxpkg import EnvProvider
    from archivebox.config.paths import get_abxpkg_env_root

    env_root = get_abxpkg_env_root()
    provider = EnvProvider(install_root=env_root, PATH=os.environ["PATH"])
    if name == "system_profiler":
        provider = provider.get_provider_with_overrides(
            overrides={name: {"version": platform.mac_ver()[0] or "0.0.0"}},
        )
    elif name == "lsb_release":
        provider = provider.get_provider_with_overrides(
            overrides={name: {"version": "1.0.0"}},
        )
    loaded = provider.load(name)
    if loaded is None or loaded.loaded_abspath is None:
        raise RuntimeError(f"abxpkg could not resolve {name}")
    projection = Path(loaded.loaded_abspath)
    expected_projection = env_root / "bin" / name
    if projection != expected_projection or not projection.is_symlink() or not os.access(projection, os.X_OK):
        raise RuntimeError(f"abxpkg did not project {name} into {expected_projection}")
    return subprocess.run([str(projection), *args], capture_output=True, text=True, check=True)


def get_vm_info():
    hw_in_docker = bool(os.getenv("IN_DOCKER", False) in ("1", "true", "True", "TRUE"))
    hw_in_vm = False
    try:
        # check for traces of docker/containerd/podman in cgroup
        with open("/proc/self/cgroup") as procfile:
            for line in procfile:
                cgroup = line.strip()  # .split('/', 1)[-1].lower()
                if "docker" in cgroup or "containerd" in cgroup or "podman" in cgroup:
                    hw_in_docker = True
    except Exception:
        pass

    hw_manufacturer = "Docker" if hw_in_docker else "Unknown"
    hw_product = "Container" if hw_in_docker else "Unknown"
    try:
        hw_uuid = machineid.id()
    except machineid.MachineIdNotFound:
        hw_uuid = "Unknown"

    if platform.system().lower() == "darwin":
        # Get macOS machine info
        hw_manufacturer = "Apple"
        hw_product = "Mac"
        try:
            # Hardware:
            #     Hardware Overview:
            #       Model Name: Mac Studio
            #       Model Identifier: Mac13,1
            #       Model Number: MJMV3LL/A
            #       ...
            #       Serial Number (system): M230YYTD77
            #       Hardware UUID: 39A12B50-1972-5910-8BEE-235AD20C8EE3
            #       ...
            result = _run_abxpkg_host_binary("system_profiler", "SPHardwareDataType")
            for line in result.stdout.split("\n"):
                if "Model Name:" in line:
                    hw_product = line.split(":", 1)[-1].strip()
                elif "Model Identifier:" in line:
                    hw_product += " " + line.split(":", 1)[-1].strip()
                elif "Hardware UUID:" in line:
                    hw_uuid = line.split(":", 1)[-1].strip()
        except Exception:
            pass
    else:
        # Linux already exposes the SMBIOS identity in sysfs. Read each field
        # independently: product_uuid may require root even when the names are
        # readable. Resolving dmidecode adds subprocesses and still cannot read
        # hardware hidden by a container or an unprivileged account.
        identity = {"sys_vendor": hw_manufacturer, "product_name": hw_product, "product_uuid": hw_uuid}
        for field in identity:
            try:
                identity[field] = (Path("/sys/class/dmi/id") / field).read_text().strip() or identity[field]
            except OSError:
                pass
        hw_manufacturer, hw_product, hw_uuid = (identity[field] for field in ("sys_vendor", "product_name", "product_uuid"))

    # Check for VM fingerprint in manufacturer/product name
    if "qemu" in hw_product.lower() or "vbox" in hw_product.lower() or "lxc" in hw_product.lower() or "vm" in hw_product.lower():
        hw_in_vm = True

    # pmap reads the same kernel mappings; no executable is needed to detect
    # user-mode QEMU in containers whose init is running under emulation.
    try:
        if "qemu" in Path("/proc/1/maps").read_text().lower():
            hw_in_vm = True
    except OSError:
        pass

    return {
        "hw_in_docker": hw_in_docker,
        "hw_in_vm": hw_in_vm,
        "hw_manufacturer": hw_manufacturer,
        "hw_product": hw_product,
        "hw_uuid": hw_uuid,
    }


def get_public_ip() -> str:
    try:
        # OpenDNS returns the public source address of the direct DNS query.
        result = _run_abxpkg_host_binary(
            "dig",
            "-4",
            "+short",
            "+time=2",
            "+tries=1",
            "myip.opendns.com",
            "@resolver1.opendns.com",
        )
        address = IPv4Address(result.stdout.strip())
        if address.is_global:
            return str(address)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        pass

    try:
        # Restrictive networks can block direct DNS while allowing HTTPS.
        with urllib.request.urlopen("https://whatismyip.akamai.com/", timeout=5) as response:
            address = ip_address(response.read(128).decode("ascii").strip())
        if address.is_global:
            return str(address)
    except (OSError, ValueError):
        pass

    return "127.0.0.1"


def get_local_ip(remote_ip: str = "1.1.1.1", remote_port: int = 80) -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((remote_ip, remote_port))
            return s.getsockname()[0]
    except Exception:
        pass
    return "127.0.0.1"


ip_addrs = lambda addrs: (a for a in addrs if a.family == socket.AF_INET)
mac_addrs = lambda addrs: (a for a in addrs if a.family == psutil.AF_LINK)


def get_dns_server() -> str:
    # Linux exposes the configured resolver directly. Starting a subprocess
    # and resolving an unrelated public domain delays every fresh collection
    # on slow/offline networks without improving its network attribution.
    if platform.system() == "Linux":
        try:
            for line in Path("/etc/resolv.conf").read_text().splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[0] == "nameserver":
                    return str(ip_address(fields[1]))
        except (OSError, ValueError):
            pass
    try:
        result = _run_abxpkg_host_binary("dig", "example.com", "A").stdout
        return result.split(";; SERVER: ", 1)[-1].split("\n")[0].split("#")[0].strip()
    except Exception:
        try:
            return Path("/etc/resolv.conf").read_text().split("nameserver ", 1)[-1].split("\n")[0].strip()
        except Exception:
            print("[red]:warning: WARNING: Could not determine DNS server, using 127.0.0.1[/red]")
            return "127.0.0.1"


def get_host_network() -> dict[str, Any]:
    default_gateway_local_ip = get_local_ip()
    gateways = psutil.net_if_addrs()

    for interface, ips in gateways.items():
        for local_ip in ip_addrs(ips):
            if default_gateway_local_ip == local_ip.address:
                # Layer-3 tunnels such as WireGuard have IP addresses but no MAC.
                mac = next(mac_addrs(ips), None)
                mac_address = mac.address if mac else ""
                public_ip = get_public_ip()
                return {
                    "hostname": max([socket.gethostname(), platform.node()], key=len),
                    "iface": interface,
                    "mac_address": mac_address,
                    "ip_local": local_ip.address,
                    "ip_public": public_ip,
                    # "is_behind_nat": local_ip.address != public_ip,
                    "dns_server": get_dns_server(),
                }

    raise Exception("Could not determine host network info")


def get_os_info() -> dict[str, Any]:
    os_release = platform.release()
    if platform.system().lower() == "darwin":
        os_release = "macOS " + platform.mac_ver()[0]
    else:
        try:
            # os-release is the distribution's canonical metadata. Reading it
            # avoids resolving and launching lsb_release on every new process.
            release = platform.freedesktop_os_release()
            os_release = release.get("PRETTY_NAME") or release.get("NAME") or os_release
        except OSError:
            pass

    return {
        "os_arch": platform.machine(),
        "os_family": platform.system().lower(),
        "os_platform": platform.platform(),
        "os_kernel": platform.version(),
        "os_release": os_release,
    }


def read_pressure(path: Path, signal: str) -> tuple[int, float]:
    """Read cumulative stall time and the kernel's ten-second pressure average."""
    line = next(line for line in path.read_text().splitlines() if line.startswith(f"{signal} "))
    fields = dict(field.split("=", 1) for field in line.split()[1:])
    return int(fields["total"]), float(fields["avg10"])


def get_host_stats(*, tmp_dir: str | None = None) -> dict[str, Any]:
    from archivebox.config.version import VERSION

    global _host_cpu_sample

    try:
        # disk_usage only needs the filesystem. Sampling each runner's
        # heartbeat must not create and remove a directory on that volume.
        # During init the runner's tmp directory may not exist yet. Its
        # nearest existing parent is on the filesystem that will hold it.
        tmp_path = Path(tmp_dir or os.environ.get("TMP_DIR") or tempfile.gettempdir())
        while not tmp_path.exists() and tmp_path != tmp_path.parent:
            tmp_path = tmp_path.parent
        tmp_usage = psutil.disk_usage(str(tmp_path))
        # Use the same full-stall PSI as capture admission. Cached RAM can
        # be reclaimed, so bytes in use cannot stand in for memory pressure.
        pressure = {}
        for path in [*(group / "memory.pressure" for group in cgroup_paths()), Path("/proc/pressure/memory")]:
            try:
                _, avg10 = read_pressure(path, "full")
                pressure["memory"] = max(pressure.get("memory", 0), avg10)
            except (OSError, ValueError, KeyError, StopIteration):
                continue
        app_usage = psutil.disk_usage(str(PACKAGE_DIR))
        data_usage = psutil.disk_usage(str(DATA_DIR))
        mem_usage = psutil.virtual_memory()
        try:
            swap_usage = psutil.swap_memory()
            swap_used_pct = swap_usage.percent
            swap_used_gb = round(swap_usage.used / 1024 / 1024 / 1024, 3)
            swap_free_gb = round(swap_usage.free / 1024 / 1024 / 1024, 3)
        except OSError:
            # Some sandboxed environments deny access to swap stats
            swap_used_pct = 0.0
            swap_used_gb = 0.0
            swap_free_gb = 0.0
        _host_cpu_sample = cpu = _cpu_stats(_host_cpu_sample)
        return {
            "sampled_at": cpu["sampled_at"],
            "node": os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip(),
            "archivebox_version": VERSION,
            "cpu_boot_time": datetime.fromtimestamp(psutil.boot_time()).isoformat(),
            "cpu_count": psutil.cpu_count(logical=False),
            "cpu_capacity": cpu["cpu_capacity"],
            "pressure_percent": pressure,
            "cpu_load": cpu["load_avg"],
            "mem_virt_used_pct": mem_usage.percent,
            "mem_virt_used_gb": round(mem_usage.used / 1024 / 1024 / 1024, 3),
            "mem_virt_free_gb": round(mem_usage.free / 1024 / 1024 / 1024, 3),
            "mem_swap_used_pct": swap_used_pct,
            "mem_swap_used_gb": swap_used_gb,
            "mem_swap_free_gb": swap_free_gb,
            "disk_tmp_used_pct": tmp_usage.percent,
            "disk_tmp_used_gb": round(tmp_usage.used / 1024 / 1024 / 1024, 3),
            "disk_tmp_free_gb": round(tmp_usage.free / 1024 / 1024 / 1024, 3),  # in GB
            "disk_app_used_pct": app_usage.percent,
            "disk_app_used_gb": round(app_usage.used / 1024 / 1024 / 1024, 3),
            "disk_app_free_gb": round(app_usage.free / 1024 / 1024 / 1024, 3),
            "disk_data_used_pct": data_usage.percent,
            "disk_data_used_gb": round(data_usage.used / 1024 / 1024 / 1024, 3),
            "disk_data_free_gb": data_usage.free / 1024**3,
        }
    except Exception:
        return {}


def get_host_guid() -> str:
    from archivebox.config.paths import get_machine_id

    return get_machine_id(length=64)


# Example usage
if __name__ == "__main__":
    host_info = {
        "guid": get_host_guid(),
        "os": get_os_info(),
        "vm": get_vm_info(),
        "net": get_host_network(),
        "stats": get_host_stats(),
    }
    print(host_info)

# {
#     'guid': '1cd2dd279f8a854...6943f2384437991a',
#     'os': {
#         'os_arch': 'arm64',
#         'os_family': 'darwin',
#         'os_platform': 'macOS-14.6.1-arm64-arm-64bit',
#         'os_kernel': 'Darwin Kernel Version 23.6.0: Mon Jul 29 21:14:30 PDT 2024; root:xnu-10063.141.2~1/RELEASE_ARM64_T6000',
#         'os_release': 'macOS 14.6.1'
#     },
#     'vm': {'hw_in_docker': False, 'hw_in_vm': False, 'hw_manufacturer': 'Apple', 'hw_product': 'Mac Studio Mac13,1', 'hw_uuid': '39A12B50-...-...-...-...'},
#     'net': {
#         'hostname': 'somehost.sub.example.com',
#         'iface': 'en0',
#         'mac_address': 'ab:cd:ef:12:34:56',
#         'ip_local': '192.168.2.18',
#         'ip_public': '123.123.123.123',
#         'dns_server': '192.168.1.1'
#     },
#     'stats': {
#         'cpu_boot_time': '2024-09-24T21:20:16',
#         'cpu_count': 10,
#         'cpu_load': (2.35693359375, 4.013671875, 4.1171875),
#         'mem_virt_used_pct': 66.0,
#         'mem_virt_used_gb': 15.109,
#         'mem_virt_free_gb': 0.065,
#         'mem_swap_used_pct': 89.4,
#         'mem_swap_used_gb': 8.045,
#         'mem_swap_free_gb': 0.955,
#         'disk_tmp_used_pct': 26.0,
#         'disk_tmp_used_gb': 113.1,
#         'disk_tmp_free_gb': 322.028,
#         'disk_app_used_pct': 56.1,
#         'disk_app_used_gb': 2138.796,
#         'disk_app_free_gb': 1675.996,
#         'disk_data_used_pct': 56.1,
#         'disk_data_used_gb': 2138.796,
#         'disk_data_free_gb': 1675.996
#     }
# }
