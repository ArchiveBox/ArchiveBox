__package__ = "archivebox.workers"

import csv
import errno
import json
import logging
import os
import shlex
import shutil
import signal
import site
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from functools import cache
from pathlib import Path
from typing import Any, Protocol, cast, TYPE_CHECKING
from xmlrpc.client import Error as XmlRpcError
from xmlrpc.client import Fault, ServerProxy

import psutil
from django.db import DatabaseError
from supervisor.xmlrpc import SupervisorTransport

from archivebox.config import CONSTANTS
from archivebox.config.paths import SUPERVISORD_SOCKET_FILENAME, get_or_create_working_tmp_dir
from archivebox.config.permissions import ARCHIVEBOX_USER
from archivebox.core.shutdown_util import (
    configured_stopwaitsecs,
    foreground_shutdown_phase,
    foreground_shutdown_signals,
    kill_remaining_processes,
    raise_if_shutdown_requested,
    wait_popen_and_kill_children,
    wait_psutil_and_kill_children,
)
from archivebox.misc.logging_util import pretty_path

if TYPE_CHECKING:
    from archivebox.base_models.models import PagedQuerySet


logger = logging.getLogger(__name__)

LOG_FILE_NAME = "supervisord.log"
CONFIG_FILE_NAME = "supervisord.conf"
PID_FILE_NAME = "supervisord.pid"
WORKERS_DIR_NAME = "workers"

# Global reference to supervisord process for cleanup
_supervisord_proc = None
_desired_supervisord_workers: dict[str, dict[str, str]] = {}
_ACTIVE_WORKER_STATES = {"STARTING", "RUNNING", "BACKOFF"}
_RUNTIME_COMPONENT_ORDER = ("orchestrator", "server")
_SUPERVISORD_ERRORS = (XmlRpcError, OSError, RuntimeError, TimeoutError)
_PROCESS_STATE_ERRORS = (DatabaseError, OSError, RuntimeError, ValueError, psutil.Error)
MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES = 256 * 1024 * 1024
MIN_DEPENDENCY_INSTALL_AVAILABLE_MEMORY_BYTES = MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES


def _shell_join(args: list[str]) -> str:
    return shlex.join(args)


def _warn_background_cleanup(context: str, err: BaseException) -> None:
    logger.warning("%s: %s", context, err, exc_info=err)


def _read_cgroup_limit(path: Path) -> int | None:
    try:
        raw_value = path.read_text().strip()
        return None if raw_value == "max" else int(raw_value)
    except (OSError, ValueError):
        return None


def _cgroup_available_memory_bytes(cgroup_root: Path) -> int | None:
    memory_max = _read_cgroup_limit(cgroup_root / "memory.max")
    memory_current = _read_cgroup_limit(cgroup_root / "memory.current")
    if memory_max is None or memory_current is None:
        return None

    try:
        stat = dict(line.split() for line in (cgroup_root / "memory.stat").read_text().splitlines())
        # Match resource admission: dirty/writeback pages cannot make room
        # immediately, but clean file cache is reclaimable under pressure.
        cache = max(
            0,
            int(stat.get("active_file", 0))
            + int(stat.get("inactive_file", 0))
            - int(stat.get("file_dirty", 0))
            - int(stat.get("file_writeback", 0)),
        )
    except (OSError, ValueError):
        cache = 0
    memory_current = max(memory_current - cache, 0)
    cgroup_available = max(memory_max - memory_current, 0)
    swap_max = _read_cgroup_limit(cgroup_root / "memory.swap.max")
    swap_current = _read_cgroup_limit(cgroup_root / "memory.swap.current")
    if swap_max is not None and swap_current is not None:
        cgroup_available += max(swap_max - swap_current, 0)
    return cgroup_available


def effective_available_memory_bytes() -> int:
    available = psutil.virtual_memory().available + psutil.swap_memory().free
    cgroup_available = _cgroup_available_memory_bytes(Path("/sys/fs/cgroup"))
    return available if cgroup_available is None else min(available, cgroup_available)


def _require_available_memory(operation: str, idle_message: str, available_bytes: int, required_bytes: int) -> None:
    if available_bytes >= required_bytes:
        return

    available_mib = available_bytes // (1024 * 1024)
    required_mib = required_bytes // (1024 * 1024)
    logger.error(
        "Not enough available memory to %s safely. Available RAM + swap: %s MiB; "
        "at least %s MiB must be free before this operation. %s "
        "Use a host/container with at least 1 GB RAM or configure swap, then run the same command again.",
        operation,
        available_mib,
        required_mib,
        idle_message.strip(),
    )
    raise SystemExit(1)


def require_server_worker_memory(available_bytes: int | None = None) -> None:
    available_bytes = effective_available_memory_bytes() if available_bytes is None else available_bytes
    _require_available_memory(
        "start ArchiveBox",
        "    No server, runner, or plugin workers were started.",
        available_bytes,
        MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES,
    )


def require_dependency_install_memory(available_bytes: int | None = None) -> None:
    available_bytes = effective_available_memory_bytes() if available_bytes is None else available_bytes
    _require_available_memory(
        "install ArchiveBox dependencies",
        "    No plugin dependency installers were started.",
        available_bytes,
        MIN_DEPENDENCY_INSTALL_AVAILABLE_MEMORY_BYTES,
    )


def archivebox_cmd(*args: str) -> list[str]:
    # Pin the projected executable: its symlink may change while supervisord
    # is still running, but an existing worker must keep its own runtime.
    return [str(resolve_env_binary("archivebox").resolve()), *args]


def archivebox_worker_environment(command: list[str], **extra: str) -> str:
    """Keep hook lookup aligned with the pinned ArchiveBox executable."""
    executable = Path(command[0])
    venv_dir = executable.parent.parent
    binary_dir = executable.parent
    inherited_venv = os.environ.get("VIRTUAL_ENV")
    stale_bin = str(Path(inherited_venv) / "bin") if inherited_venv else None
    paths = [str(binary_dir)]
    paths.extend(path for path in os.environ.get("PATH", "").split(os.pathsep) if path and path != str(binary_dir) and path != stale_bin)
    if command[0] == sys.executable:
        # These workers bypass the CLI launcher. Carry over dependencies it
        # added with site.addsitedir(), without exporting the collection or
        # replacing the interpreter's own site-packages.
        standard = {*site.getsitepackages(), site.getusersitepackages()}
        inherited = os.environ.get("PYTHONPATH")
        packages = inherited.split(os.pathsep) if inherited else []
        for entry in sys.path:
            if (
                entry.endswith(("/site-packages", "/dist-packages"))
                and os.path.isabs(entry)
                and entry not in standard
                and entry not in packages
            ):
                packages.append(entry)
        if packages:
            extra["PYTHONPATH"] = os.pathsep.join(packages)
    values = {
        "PATH": os.pathsep.join(paths),
        "VIRTUAL_ENV": str(venv_dir) if (venv_dir / "pyvenv.cfg").is_file() else "",
        **extra,
    }
    return ",".join(f"{key}={json.dumps(value)}" for key, value in values.items())


def resolve_env_binary(name: str) -> Path:
    from abxpkg import EnvProvider

    from archivebox.config.paths import get_abxpkg_env_root

    env_root = get_abxpkg_env_root()
    runtime_bin_dir = Path(sys.executable).parent
    provider_path = os.pathsep.join(
        str(path)
        for path in (
            str(runtime_bin_dir),
            *os.environ.get("PATH", "").split(os.pathsep),
        )
        if path
    )
    provider = EnvProvider(install_root=env_root, PATH=provider_path)
    distribution = {"archivebox": "archivebox", "supervisord": "supervisor", "daphne": "daphne"}.get(name)
    if distribution and (runtime_bin_dir / name).is_file():
        from importlib.metadata import version

        # These entry points belong to this Python environment (first in PATH).
        # Package metadata is authoritative and avoids booting another Python
        # interpreter merely to ask ArchiveBox/Supervisor for their versions.
        provider = provider.get_provider_with_overrides(overrides={name: {"version": version(distribution)}})
    loaded = provider.load(name)
    if loaded is None or loaded.loaded_abspath is None:
        raise RuntimeError(f"abxpkg could not resolve {name}")
    return Path(loaded.loaded_abspath)


def _record_supervisord_process(proc: subprocess.Popen) -> None:
    try:
        from datetime import datetime

        from django.utils import timezone

        from archivebox.machine.models import PROCESS_PID_NAMESPACE_KEY, Machine, Process, get_current_pid_namespace

        try:
            started_at = datetime.fromtimestamp(psutil.Process(proc.pid).create_time(), tz=timezone.get_current_timezone())
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            started_at = timezone.now()

        Process.objects.create(
            machine=Machine.current(),
            parent=Process.current(),
            process_type=Process.TypeChoices.SUPERVISORD,
            worker_type="supervisord",
            pwd=str(CONSTANTS.DATA_DIR),
            cmd=proc.args,
            # A replacement container reuses the collection and can assign
            # this same PID to an unrelated process seconds after startup.
            env={PROCESS_PID_NAMESPACE_KEY: get_current_pid_namespace()},
            pid=proc.pid,
            started_at=started_at,
            status=Process.StatusChoices.RUNNING,
            timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
        )
    except _PROCESS_STATE_ERRORS as err:
        _warn_background_cleanup("Could not record supervisord process", err)


def _fallback_supervisord_process_from_db():
    try:
        from archivebox.machine.models import Machine, Process

        for process in Process.objects.filter(
            machine=Machine.current(),
            process_type=Process.TypeChoices.SUPERVISORD,
            status=Process.StatusChoices.RUNNING,
            pwd=str(CONSTANTS.DATA_DIR),
        ).order_by("-started_at", "-created_at"):
            proc = process.proc
            if proc is not None:
                return proc
            process.mark_exited(exit_code=0)
    except _PROCESS_STATE_ERRORS:
        return None
    return None


def _live_supervisord_processes_from_db():
    """Return live supervisord parents recorded for this DATA_DIR.

    The socket/config files are generated runtime projection and can move when
    TMP_DIR changes or falls back. Process rows are the durable coordination
    state, so takeover/shutdown must stop every live supervisord recorded for
    this collection, not only the one reachable at the current socket path.
    """

    try:
        from archivebox.machine.models import Machine, Process

        Process.cleanup_stale_running(machine=Machine.current())
        rows = Process.objects.filter(
            machine=Machine.current(),
            process_type=Process.TypeChoices.SUPERVISORD,
            status=Process.StatusChoices.RUNNING,
            pwd=str(CONSTANTS.DATA_DIR),
        )
        live = []
        # Release each read before OS inspection or exit-state writes; supervisor
        # cleanup must not hold a cursor while other processes enqueue work.
        for process in cast("PagedQuerySet", rows.order_by("pk")).paged_iterator(chunk_size=20):
            proc = process.proc
            if proc is not None:
                live.append((process, proc))
            else:
                process.mark_exited(exit_code=0)
        return live
    except _PROCESS_STATE_ERRORS:
        return []


def _stop_older_supervisord_processes(*, current_pid: int, current_started_at: float, timeout: float) -> None:
    """Stop older supervisord parents for this DATA_DIR after a start race.

    Lazy daemon users such as `archivebox list --search ...` may race to start
    a plugin service. The durable Process table is the arbiter: after this parent is
    recorded, kill only live supervisord rows that started before this one.
    If another parent started later, leave it alone so newest healthy owner wins.
    """

    for process, proc in _live_supervisord_processes_from_db():
        if proc.pid == current_pid:
            continue
        try:
            if proc.create_time() >= current_started_at:
                continue
            logger.info(f"[*] Stopping older supervisord process (pid={proc.pid})...")
            children = proc.children(recursive=True)
            proc.terminate()
            for child in children:
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            wait_psutil_and_kill_children(proc, children, timeout=timeout)
            process.mark_exited(exit_code=0)
        except psutil.NoSuchProcess:
            process.mark_exited(exit_code=0)
        except (BrokenPipeError, OSError, psutil.TimeoutExpired):
            pass


def RUNNER_WORKER():
    command = archivebox_cmd("run", "--daemon")
    return {
        "name": "worker_runner",
        "command": _shell_join(command),
        "autostart": "false",
        "autorestart": "true",
        # Mark the long-lived runner child so its own SIGINT/SIGTERM path exits
        # with a signal code instead of running foreground server cleanup. That
        # keeps "kill just archivebox run --daemon" as a worker restart event;
        # only killing the parent server or supervisord should stop the stack.
        "environment": archivebox_worker_environment(command, PYTHONUNBUFFERED="1", COLUMNS="200", ARCHIVEBOX_RUNNER_DAEMON="1"),
        "stopasgroup": "true",
        "killasgroup": "true",
        "stopwaitsecs": "30",
        "stdout_logfile": "logs/worker_runner.log",
        "redirect_stderr": "true",
    }


def RUNNER_ONCE_WORKER(args, name="worker_runner_once"):
    command = archivebox_cmd("run", "--no-stdin", *args)
    return {
        **RUNNER_WORKER(),
        "name": name,
        "command": _shell_join(command),
        # One-shot foreground jobs are awaited by the command that launched them,
        # so they keep the normal cooperative shutdown path instead of the daemon
        # marker that tells supervisord to restart an independently killed worker.
        "environment": archivebox_worker_environment(command, PYTHONUNBUFFERED="1", COLUMNS="200"),
        "autorestart": "false",
        "stopwaitsecs": "1",
        "stdout_logfile": f"logs/{name}.log",
    }


def RUNNER_WATCH_WORKER(bind_url):
    command = archivebox_cmd("manage", "runner_watch", f"--bind-url={bind_url}")
    return {
        "name": "worker_runner_watch",
        "command": _shell_join(command),
        "environment": archivebox_worker_environment(command),
        "autostart": "false",
        "autorestart": "true",
        "stdout_logfile": "logs/worker_runner_watch.log",
        "redirect_stderr": "true",
    }


def SUPERVISORD_PARENT_WATCHDOG_WORKER(
    *,
    owner_pid: int,
    owner_started_at: float,
    supervisord_pid: int,
    supervisord_started_at: float,
):
    watchdog_script = Path(__file__).with_name("supervisord_parent_watchdog.py")
    return {
        "name": "worker_supervisord_parent_watchdog",
        "environment": archivebox_worker_environment([sys.executable]),
        "command": _shell_join(
            [
                sys.executable,
                str(watchdog_script),
                f"--owner-pid={owner_pid}",
                f"--owner-started-at={owner_started_at}",
                f"--supervisord-pid={supervisord_pid}",
                f"--supervisord-started-at={supervisord_started_at}",
            ],
        ),
        "autostart": "false",
        "autorestart": "false",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stopwaitsecs": "1",
        "stdout_logfile": "logs/worker_supervisord_parent_watchdog.log",
        "redirect_stderr": "true",
    }


def SERVER_WORKER(host: str, port: str) -> dict[str, str]:
    from archivebox.workers.resource_admission import resource_admission

    # Uvicorn pauses ASGI sends when the client stops reading. Daphne buffered
    # complete archive downloads in RAM despite our async file iterator.
    # The shared binary projection may belong to another ArchiveBox install.
    # Its server shebang would load that install's plugins/templates even when
    # the CLI and crawl workers use this runtime, so retain the caller's Python.
    # Retain Daphne's 1 MiB WebSocket message bound. The launcher owns native
    # ASGI lifespan and honors Uvicorn's WEB_CONCURRENCY worker setting.
    command = [
        sys.executable,
        "-m",
        "archivebox.workers.http_server",
        f"--host={host.strip('[]')}",
        f"--port={port}",
        "--ws-max-size=1048576",
    ]
    return {
        "name": "worker_uvicorn",
        "command": _shell_join(command),
        # Django's short-lived request threads otherwise leave many glibc
        # arenas retaining freed preview/SQLite buffers after requests finish.
        # Set before exec: changing os.environ inside Python is too late.
        "environment": archivebox_worker_environment(
            command,
            MALLOC_ARENA_MAX=os.environ.get("MALLOC_ARENA_MAX", "2"),
            WEB_CONCURRENCY=os.environ.get("WEB_CONCURRENCY") or str(resource_admission.http_workers()),
        ),
        # Supervisor replaces the group on config updates. The web listener
        # must come back even when no ArchiveBox caller is waiting to start it.
        "autostart": "true",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        # HTTP lifespan closes plugin exporters after requests finish. Allow
        # their native 30-second drain budget plus observer/SDK cleanup before
        # Supervisor escalates; this does not unblock stuck filesystem calls.
        "stopwaitsecs": "35",
        "stdout_logfile": "logs/worker_uvicorn.log",
        "redirect_stderr": "true",
    }


def RUNSERVER_WORKER(host: str, port: str, *, reload: bool, nothreading: bool = False):
    command = archivebox_cmd("manage", "runserver", f"{host}:{port}")
    if not reload:
        command.append("--noreload")
    if nothreading:
        command.append("--nothreading")

    environment = {"ARCHIVEBOX_RUNSERVER": "1"}
    if reload:
        environment.update(ARCHIVEBOX_AUTORELOAD="1", ARCHIVEBOX_RUNSERVER_BIND_URL=f"http://{host}:{port}")

    return {
        "name": "worker_runserver",
        "command": _shell_join(command),
        "environment": archivebox_worker_environment(command, **environment),
        "autostart": "false",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stopwaitsecs": "1",
        "stdout_logfile": "logs/worker_runserver.log",
        "redirect_stderr": "true",
    }


def is_port_in_use(host: str, port: int) -> bool:
    """Probe the actual address family; report only bind conflicts as busy."""
    for family, socktype, proto, _, address in socket.getaddrinfo(host.strip("[]"), port, type=socket.SOCK_STREAM):
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6 and address[0] == "::":
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                sock.bind(address)
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                return True
            raise
    return False


@cache
def get_sock_file():
    """Get the path to the supervisord socket file.

    Supervisord-managed workers inherit SUPERVISOR_SERVER_URL from their parent
    supervisord. They must keep using that socket so worker code cannot
    accidentally start a nested supervisord.
    """
    server_url = os.environ.get("SUPERVISOR_SERVER_URL", "")
    if server_url.startswith("unix://"):
        return Path(server_url.removeprefix("unix://"))

    TMP_DIR = get_or_create_working_tmp_dir(autofix=True, quiet=False)
    assert TMP_DIR, "Failed to find or create a writable TMP_DIR!"
    return TMP_DIR / SUPERVISORD_SOCKET_FILENAME


def writable_log_path(path: Path) -> Path:
    """Keep optional process output separate from required control files."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            # Opening an existing log can succeed with zero bytes available.
            # Supervisor configures these files before starting any workers.
            if os.fstatvfs(stream.fileno()).f_bavail == 0:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    except OSError as error:
        logger.warning("Cannot write %s: %s. Disabling this log.", path, error)
        return Path(os.devnull)
    return path


def create_supervisord_config(log_file: Path):
    SOCK_FILE = get_sock_file()
    WORKERS_DIR = SOCK_FILE.parent / WORKERS_DIR_NAME
    CONFIG_FILE = SOCK_FILE.parent / CONFIG_FILE_NAME
    PID_FILE = SOCK_FILE.parent / PID_FILE_NAME
    user_config = f"user = {ARCHIVEBOX_USER}" if os.geteuid() == 0 and ARCHIVEBOX_USER != 0 else ""
    environment = ",".join(
        f"{key}={json.dumps(str(value))}"
        for key, value in {
            "IS_SUPERVISORD_PARENT": "true",
            "COLUMNS": "200",
            "DATA_DIR": CONSTANTS.DATA_DIR,
            "TMP_DIR": SOCK_FILE.parent,
        }.items()
    )

    config_content = f"""
[supervisord]
nodaemon = true
silent = true
environment = {environment}
pidfile = {PID_FILE}
logfile = {log_file}
{"logfile_maxbytes = 0" if log_file == Path(os.devnull) else ""}
childlogdir = {SOCK_FILE.parent if log_file == Path(os.devnull) else CONSTANTS.LOGS_DIR}
directory = {CONSTANTS.DATA_DIR}
strip_ansi = true
nocleanup = true
{user_config}

[unix_http_server]
file = {SOCK_FILE}
chmod = 0700

[supervisorctl]
serverurl = unix://{SOCK_FILE}

[rpcinterface:supervisor]
supervisor.rpcinterface_factory = supervisor.rpcinterface:make_main_rpcinterface

[include]
files = {WORKERS_DIR}/*.conf

"""
    CONFIG_FILE.write_text(config_content)
    Path.mkdir(WORKERS_DIR, exist_ok=True, parents=True)
    for worker_conf in WORKERS_DIR.glob("*.conf"):
        worker_conf.unlink(missing_ok=True)

    (WORKERS_DIR / "initial_startup.conf").write_text("")  # hides error about "no files found to include" when supervisord starts


def _worker_environment_value(daemon: dict[str, str], key: str) -> str | None:
    environment = daemon.get("environment")
    if not environment:
        return None

    try:
        fields = next(csv.reader([environment], skipinitialspace=True))
    except csv.Error:
        fields = str(environment).split(",")

    for field in fields:
        name, separator, value = field.partition("=")
        if separator and name == key:
            try:
                return str(json.loads(value))
            except json.JSONDecodeError:
                return value.strip('"')
    return None


def _worker_log_base_dir(daemon: dict[str, str]) -> Path:
    data_dir = _worker_environment_value(daemon, "DATA_DIR")
    return Path(data_dir) if data_dir else CONSTANTS.DATA_DIR


def create_worker_config(daemon):
    """Create a supervisord worker config file for a given daemon"""
    SOCK_FILE = get_sock_file()
    WORKERS_DIR = SOCK_FILE.parent / WORKERS_DIR_NAME
    log_base_dir = _worker_log_base_dir(daemon)

    Path.mkdir(WORKERS_DIR, exist_ok=True, parents=True)
    name = daemon["name"]
    worker_conf = WORKERS_DIR / f"{name}.conf"

    worker_str = f"[program:{name}]\n"
    if "startsecs" not in daemon:
        worker_str += "startsecs=0\n"
    for key, value in daemon.items():
        if key in {"name", "service"}:
            continue
        if key in ("stdout_logfile", "stderr_logfile"):
            logfile_path = Path(value)
            if not logfile_path.is_absolute():
                logfile_path = log_base_dir / logfile_path
            value = "NONE" if writable_log_path(logfile_path) == Path(os.devnull) else str(logfile_path)
        # Worker values are literals, not Supervisor interpolation templates.
        # In particular IPv6 interface scopes contain a literal percent sign.
        worker_str += f"{key}={str(value).replace('%', '%%')}\n"
    worker_str += "\n"

    worker_conf.write_text(worker_str)


def _current_foreground_supervisord_watchdog_args():
    if not _supervisord_proc or _supervisord_proc.poll() is not None:
        return None

    try:
        from archivebox.machine.models import Machine, Process

        current = Process.current()
        rows = Process.objects.filter(
            machine=Machine.current(),
            process_type=Process.TypeChoices.SUPERVISORD,
            status=Process.StatusChoices.RUNNING,
            pwd=str(CONSTANTS.DATA_DIR),
            pid=_supervisord_proc.pid,
            parent=current,
        ).order_by("pk")
        for process in cast("PagedQuerySet", rows).paged_iterator(chunk_size=10):
            if process.is_running:
                owner = psutil.Process(current.pid)
                supervisord = psutil.Process(process.pid)
                return {
                    "owner_pid": owner.pid,
                    "owner_started_at": owner.create_time(),
                    "supervisord_pid": supervisord.pid,
                    "supervisord_started_at": supervisord.create_time(),
                }
    except _PROCESS_STATE_ERRORS:
        return None
    return None


def sync_supervisord_workers(supervisor, workers: list[tuple[dict[str, Any], bool]], *, prune: bool = True):
    """Project desired workers into supervisord from ArchiveBox-owned state.

    The worker conf files are generated supervisor input only. They are never
    treated as durable ArchiveBox state; callers either pass a complete worker
    set with prune=True or add one explicit worker with prune=False.
    """
    assert supervisor.getPID()

    SOCK_FILE = get_sock_file()
    WORKERS_DIR = SOCK_FILE.parent / WORKERS_DIR_NAME
    Path.mkdir(WORKERS_DIR, exist_ok=True, parents=True)

    global _desired_supervisord_workers

    watchdog_args = _current_foreground_supervisord_watchdog_args()
    if watchdog_args is not None:
        watchdog = SUPERVISORD_PARENT_WATCHDOG_WORKER(**watchdog_args)
        if all(worker["name"] != watchdog["name"] for worker, _lazy in workers):
            workers = [*workers, (watchdog, False)]

    desired = {worker["name"]: (worker, lazy) for worker, lazy in workers}
    if prune:
        _desired_supervisord_workers = {name: worker for name, (worker, _lazy) in desired.items()}
    else:
        _desired_supervisord_workers.update({name: worker for name, (worker, _lazy) in desired.items()})
    if prune:
        for worker_conf in WORKERS_DIR.glob("*.conf"):
            worker_conf.unlink(missing_ok=True)

    for worker, _lazy in desired.values():
        create_worker_config(worker)

    added, changed, removed = supervisor.reloadConfig()[0]
    for group in removed:
        try:
            supervisor.stopProcessGroup(group)
        except _SUPERVISORD_ERRORS as err:
            _warn_background_cleanup(f"Could not stop removed supervisord group {group}", err)
        supervisor.removeProcessGroup(group)
    for group in changed:
        try:
            supervisor.stopProcessGroup(group)
        except _SUPERVISORD_ERRORS as err:
            _warn_background_cleanup(f"Could not stop changed supervisord group {group}", err)
        supervisor.removeProcessGroup(group)
        supervisor.addProcessGroup(group)
    for group in added:
        supervisor.addProcessGroup(group)

    procs_by_name = {}
    for worker_name, (_worker, lazy) in desired.items():
        logger.info(f"[*] Supervisord syncing subprocess worker: {worker_name}...")
        for _ in range(25):
            proc = get_worker(supervisor, worker_name)
            if proc is None:
                time.sleep(0.2)
                continue
            if proc["statename"] == "RUNNING":
                logger.info(f"     - Worker {worker_name}: already {proc['statename']} ({proc['description']})")
                procs_by_name[worker_name] = proc
                break
            if not lazy:
                service = _worker.get("service", {})
                target = service.get("bind")
                if target is not None:
                    bind_host, bind_port = target
                    stop_stale_service_processes(_worker, supervisor_pid=supervisor.getPID())
                    if is_port_in_use(bind_host, bind_port):
                        logger.warning(
                            f"[*] Cannot bind {bind_host}:{bind_port}; "
                            f"skipping {worker_name}. Do you have another service already running on that port?",
                        )
                        procs_by_name[worker_name] = proc
                        break
                supervisor.startProcessGroup(worker_name, True)
                proc = supervisor.getProcessInfo(worker_name)
                logger.info(f"     - Worker {worker_name}: started {proc['statename']} ({proc['description']})")
            else:
                logger.info(f"     - Worker {worker_name}: configured {proc['statename']} ({proc['description']})")
            procs_by_name[worker_name] = proc
            break
        else:
            raise RuntimeError(f"Failed to sync worker {worker_name}! Only found: {supervisor.getAllProcessInfo()}")

    return procs_by_name


class Supervisor(Protocol):
    """The supervisor XML-RPC namespace. ServerProxy alone only describes the wire types."""

    def getPID(self) -> int: ...
    def getState(self) -> dict[str, int | str]: ...
    def getProcessInfo(self, name: str) -> dict[str, Any]: ...
    def getAllProcessInfo(self) -> list[dict[str, Any]]: ...
    def getAllConfigInfo(self) -> list[dict[str, Any]]: ...
    def tailProcessStdoutLog(self, name: str, offset: int, length: int) -> tuple[str, int, bool]: ...
    def signalProcess(self, name: str, signal: str) -> bool: ...
    def stopProcess(self, name: str, wait: bool = True) -> bool: ...
    def stopAllProcesses(self, wait: bool = True) -> list[dict[str, Any]]: ...
    def shutdown(self) -> bool: ...


def get_existing_supervisord_process(*, quiet: bool = False, waiting_for_startup: bool = False):
    SOCK_FILE = get_sock_file()
    try:
        transport = SupervisorTransport(None, None, f"unix://{SOCK_FILE}")
        server = ServerProxy(
            "http://localhost",
            transport=transport,
        )  # user:pass@localhost doesn't work for some reason with unix://.sock, cant seem to silence CRIT no-auth warning
        supervisor = cast(Supervisor, server.supervisor)
        current_state = supervisor.getState()
        if current_state["statename"] == "RUNNING":
            pid = supervisor.getPID()
            if not quiet:
                logger.info(f"[*] Supervisord connected (pid={pid}) via unix://{pretty_path(SOCK_FILE, color=False)}.")
            return supervisor
    except FileNotFoundError:
        return None
    except Fault as err:
        if err.faultCode == 6 and "SHUTDOWN_STATE" in str(err):
            if not quiet:
                logger.info(f"[*] Supervisord is already shutting down via unix://{pretty_path(SOCK_FILE, color=False)}.")
            return None
        if not quiet:
            logger.exception(f"Error connecting to existing supervisord: {err!s}")
        return None
    except _SUPERVISORD_ERRORS as e:
        # Supervisor publishes its Unix socket before it starts listening.
        if not quiet and not (waiting_for_startup and isinstance(e, ConnectionRefusedError)):
            logger.exception(f"Error connecting to existing supervisord: {e!s}")
        return None


def enable_allauth() -> None:
    # Web workers skip the CLI's startup migrations. Keep serving if setup fails.
    if supervisor := get_existing_supervisord_process(quiet=True):
        subprocess.run(archivebox_cmd("manage", "migrate", "--noinput"), check=True, timeout=60)
        # Only the multiprocess manager handles HUP. Supervisor replaces a single worker on exit.
        supervisor.signalProcess("worker_uvicorn", "SIGTERM" if os.environ.get("WEB_CONCURRENCY") == "1" else "SIGHUP")


class SupervisordConnectionCache:
    """Reuse one XML-RPC proxy until it fails, avoiding hot-loop reconnects."""

    def __init__(self, *, quiet: bool = False):
        self.quiet = quiet
        self.supervisor = None

    def clear(self) -> None:
        self.supervisor = None

    def get(self):
        if self.supervisor is not None:
            try:
                self.supervisor.getPID()
                return self.supervisor
            except _SUPERVISORD_ERRORS:
                self.supervisor = None

        supervisor = get_existing_supervisord_process(quiet=self.quiet)
        if supervisor is None:
            return None

        self.supervisor = supervisor
        return supervisor


def stop_existing_supervisord_process():
    global _supervisord_proc
    SOCK_FILE = get_sock_file()
    PID_FILE = SOCK_FILE.parent / PID_FILE_NAME
    stop_grace_seconds = configured_stopwaitsecs(tuple(_desired_supervisord_workers.values()))
    live_supervisord = _live_supervisord_processes_from_db()

    # Hooks use separate process groups and can be reparented as soon as their
    # runner exits. Retain their process identities before requesting shutdown.
    old_children: set[psutil.Process] = set()
    old_supervisors = [proc for _process, proc in live_supervisord]
    fallback = _fallback_supervisord_process_from_db()
    if fallback is not None:
        old_supervisors.append(fallback)
    if _supervisord_proc is not None and _supervisord_proc.poll() is None:
        try:
            old_supervisors.append(psutil.Process(_supervisord_proc.pid))
        except psutil.NoSuchProcess:
            pass
    for proc in old_supervisors:
        try:
            old_children.update(proc.children(recursive=True))
        except psutil.NoSuchProcess:
            pass

    for process, _proc in live_supervisord:
        if process is None or process.parent_id is None:
            continue
        owner = process.parent
        if owner.pid == os.getpid() or not owner.is_running:
            continue
        owner_proc = owner.proc
        if owner_proc is None:
            owner.mark_exited(exit_code=0)
            continue
        if owner_proc.ppid() > 1:
            continue
        try:
            logger.info(f"[*] Stopping older ArchiveBox runtime owner (pid={owner_proc.pid})...")
            owner_proc.terminate()
            try:
                owner_proc.wait(timeout=min(stop_grace_seconds, 5))
            except psutil.TimeoutExpired:
                owner_proc.kill()
                owner_proc.wait(timeout=2)
            owner.mark_exited(exit_code=0)
        except psutil.NoSuchProcess:
            owner.mark_exited(exit_code=0)
        except (BrokenPipeError, OSError, psutil.TimeoutExpired):
            pass

    supervisor = get_existing_supervisord_process(quiet=True)
    supervisor_pid = None
    supervisor_shutdown_requested = False
    if supervisor is not None:
        try:
            supervisor_pid = supervisor.getPID()
        except _SUPERVISORD_ERRORS:
            supervisor_pid = None
        # Ask supervisord to stop each worker first so child shutdown follows
        # each worker's own stopasgroup/killasgroup/stopwaitsecs settings. The
        # direct psutil kill path below is only the final cleanup bound.
        try:
            final_states = {"STOPPED", "EXITED", "FATAL", "UNKNOWN"}
            if any(proc["statename"] not in final_states for proc in supervisor.getAllProcessInfo()):
                supervisor.stopAllProcesses(False)
                deadline = time.monotonic() + stop_grace_seconds
                while time.monotonic() < deadline:
                    if all(proc["statename"] in final_states for proc in supervisor.getAllProcessInfo()):
                        break
                    time.sleep(0.2)
        except Fault as err:
            if err.faultCode != 6 or "SHUTDOWN_STATE" not in str(err):
                logger.exception(f"Error stopping supervisord workers: {err!s}")
        except _SUPERVISORD_ERRORS as err:
            logger.exception(f"Error stopping supervisord workers: {err!s}")

        try:
            supervisor.shutdown()
            supervisor_shutdown_requested = True
        except Fault as err:
            if err.faultCode == 6 and "SHUTDOWN_STATE" in str(err):
                supervisor_shutdown_requested = True
            else:
                logger.exception(f"Error shutting down supervisord: {err!s}")
        except _SUPERVISORD_ERRORS:
            supervisor_shutdown_requested = True

    try:
        # First try to stop via the global proc reference
        if _supervisord_proc and _supervisord_proc.poll() is None:
            try:
                logger.info(f"[*] Stopping supervisord process (pid={_supervisord_proc.pid})...")
                try:
                    psutil_proc = psutil.Process(_supervisord_proc.pid)
                    children = psutil_proc.children(recursive=True)
                except psutil.NoSuchProcess:
                    children = []
                if not supervisor_shutdown_requested:
                    _supervisord_proc.terminate()
                wait_popen_and_kill_children(_supervisord_proc, children, timeout=stop_grace_seconds)
            except (BrokenPipeError, OSError):
                pass
            finally:
                stopped_pid = _supervisord_proc.pid
                _supervisord_proc = None
        else:
            stopped_pid = None

        live_supervisord = _live_supervisord_processes_from_db()
        if stopped_pid is not None:
            live_supervisord = [(process, proc) for process, proc in live_supervisord if proc.pid != stopped_pid]
        if not live_supervisord:
            proc = _fallback_supervisord_process_from_db()
            live_supervisord = [] if proc is None else [(None, proc)]
        if not live_supervisord:
            return

        for process, proc in live_supervisord:
            try:
                logger.info(f"[*] Stopping older supervisord process (pid={proc.pid})...")
                children = proc.children(recursive=True)
                if not supervisor_shutdown_requested or supervisor is None or proc.pid != supervisor_pid:
                    proc.terminate()
                    for child in children:
                        try:
                            child.terminate()
                        except psutil.NoSuchProcess:
                            pass
                wait_psutil_and_kill_children(proc, children, timeout=stop_grace_seconds)
                if process is not None:
                    process.mark_exited(exit_code=0)
            except psutil.NoSuchProcess:
                if process is not None:
                    process.mark_exited(exit_code=0)
            except (BrokenPipeError, OSError, psutil.TimeoutExpired, Fault):
                pass
    finally:
        kill_remaining_processes(list(old_children))
        try:
            # clear PID file and socket file
            PID_FILE.unlink(missing_ok=True)
            get_sock_file().unlink(missing_ok=True)
        except OSError as err:
            _warn_background_cleanup("Could not clear supervisord pid/socket files", err)


def stop_own_supervisord_process(*, record_exit: bool = True):
    """Stop only the supervisord child started by this Python process."""

    global _supervisord_proc

    if not _supervisord_proc or _supervisord_proc.poll() is not None:
        reap_foreground_supervisord_process()
        return False

    stopped_pid = _supervisord_proc.pid
    try:
        logger.info(f"[*] Stopping supervisord process (pid={stopped_pid})...")
        try:
            psutil_proc = psutil.Process(stopped_pid)
            children = psutil_proc.children(recursive=True)
        except psutil.NoSuchProcess:
            children = []

        # Foreground server shutdown should be fast and power-loss tolerant.
        # ArchiveBox state is durable enough to recover interrupted crawls, so
        # do not let supervisord spend worker stopwaitsecs draining the runner.
        try:
            os.killpg(stopped_pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            _supervisord_proc.terminate()
        for child in children:
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        wait_popen_and_kill_children(_supervisord_proc, children, timeout=2.0, kill_timeout=1.0)
        if record_exit:
            try:
                from archivebox.machine.models import Machine, Process

                rows = Process.objects.filter(
                    machine=Machine.current(),
                    process_type=Process.TypeChoices.SUPERVISORD,
                    status=Process.StatusChoices.RUNNING,
                    pwd=str(CONSTANTS.DATA_DIR),
                    pid=stopped_pid,
                ).order_by("pk")
                for process in cast("PagedQuerySet", rows).paged_iterator(chunk_size=10):
                    process.mark_exited(exit_code=0)
            except _PROCESS_STATE_ERRORS as err:
                _warn_background_cleanup("Could not mark supervisord process exited", err)
    except (BrokenPipeError, OSError, psutil.TimeoutExpired):
        pass
    finally:
        try:
            SOCK_FILE = get_sock_file()
            PID_FILE = SOCK_FILE.parent / PID_FILE_NAME
            if PID_FILE.exists() and PID_FILE.read_text().strip() == str(stopped_pid):
                PID_FILE.unlink(missing_ok=True)
                SOCK_FILE.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError) as err:
            _warn_background_cleanup("Could not clear owned supervisord pid/socket files", err)
        _supervisord_proc = None
    return True


def reap_foreground_supervisord_process() -> None:
    """Reap the supervisord child owned by this foreground parent if it exited."""

    global _supervisord_proc
    if _supervisord_proc and _supervisord_proc.poll() is not None:
        _supervisord_proc = None


def _log_supervisord_startup_failure(proc: subprocess.Popen, sock_file: Path) -> None:
    # A missing socket and a listener that never answers have different causes.
    # Capture state before cleanup can erase the evidence.
    exit_code = proc.poll()
    state = "exited" if exit_code is not None else "unknown"
    if exit_code is None:
        try:
            state = psutil.Process(proc.pid).status()
        except psutil.Error:
            pass
    try:
        sock_file.lstat()
        socket_present = True
    except FileNotFoundError:
        socket_present = False
    except OSError:
        socket_present = None
    logger.warning(
        "Supervisord did not become ready (pid=%s, process_status=%s, exit_code=%s, socket_present=%s)",
        proc.pid,
        state,
        exit_code,
        socket_present,
    )


def start_new_supervisord_process(daemonize=False):
    if os.environ.get("SUPERVISOR_SERVER_URL"):
        raise RuntimeError("Refusing to start a nested supervisord from inside a supervisord-managed worker")

    SOCK_FILE = get_sock_file()
    WORKERS_DIR = SOCK_FILE.parent / WORKERS_DIR_NAME
    LOG_FILE = writable_log_path(CONSTANTS.LOGS_DIR / LOG_FILE_NAME)
    CONFIG_FILE = SOCK_FILE.parent / CONFIG_FILE_NAME
    PID_FILE = SOCK_FILE.parent / PID_FILE_NAME
    stop_grace_seconds = configured_stopwaitsecs(tuple(_desired_supervisord_workers.values()))

    logger.info(f"[*] Supervisord starting{' in background' if daemonize else ''}...")
    pretty_log_path = pretty_path(LOG_FILE, color=False)
    logger.info(f"    > Writing supervisord logs to: {pretty_log_path}")
    logger.info(f"    > Writing task worker logs to: {pretty_log_path.replace('supervisord.log', 'worker_*.log')}")
    logger.info(f"    > Using supervisord config file: {pretty_path(CONFIG_FILE, color=False)}")
    logger.info(f"    > Using supervisord UNIX socket: {pretty_path(SOCK_FILE, color=False)}")

    # clear out existing stale state files
    shutil.rmtree(WORKERS_DIR, ignore_errors=True)
    PID_FILE.unlink(missing_ok=True)
    get_sock_file().unlink(missing_ok=True)
    CONFIG_FILE.unlink(missing_ok=True)

    # create the supervisord config file
    create_supervisord_config(LOG_FILE)

    # Open log file for supervisord output
    command = [sys.executable, str(Path(__file__).with_name("supervisord.py")), f"--configuration={CONFIG_FILE}"]

    # Supervisor reports file-handler errors on stderr. Pointing stderr
    # back at that file makes ENOSPC in a single worker log kill Supervisor
    # and orphan all workers. Its own rotating activity log stays enabled.
    error_output = subprocess.DEVNULL if daemonize or os.environ.get("ARCHIVEBOX_SERVER_DAEMON_CHILD") else None
    with open(LOG_FILE, "a") as log_handle:
        if daemonize:
            # Start supervisord in background (daemon mode)
            proc = subprocess.Popen(
                command,
                stdin=None,
                stdout=log_handle,
                stderr=error_output,
                start_new_session=True,
            )
            current_started_at = psutil.Process(proc.pid).create_time()
            _record_supervisord_process(proc)
            supervisor = wait_for_supervisord_ready()
            if supervisor is None:
                _log_supervisord_startup_failure(proc, SOCK_FILE)
            _stop_older_supervisord_processes(current_pid=proc.pid, current_started_at=current_started_at, timeout=stop_grace_seconds)
            return supervisor

        # Keep supervisord foreground-owned by this process, but isolate it
        # from terminal Ctrl+C. The ArchiveBox parent owns user-facing server
        # signals and stops supervisord explicitly, so Ctrl+C does not also
        # hit crawl workers and trigger the crawl-interactive abort flow.
        proc = subprocess.Popen(
            command,
            stdin=None,
            stdout=log_handle,
            stderr=error_output,
            start_new_session=True,
        )

        # Store the process so we can wait on it later
        global _supervisord_proc
        _supervisord_proc = proc
        current_started_at = psutil.Process(proc.pid).create_time()
        _record_supervisord_process(proc)

        supervisor = wait_for_supervisord_ready()
        if supervisor is None:
            _log_supervisord_startup_failure(proc, SOCK_FILE)
        _stop_older_supervisord_processes(current_pid=proc.pid, current_started_at=current_started_at, timeout=stop_grace_seconds)
        return supervisor


def wait_for_supervisord_ready(max_wait_sec: float = 5.0, interval_sec: float = 0.1, *, quiet: bool = False):
    """Poll for supervisord readiness without a fixed startup sleep."""
    deadline = time.monotonic() + max_wait_sec
    supervisor = None
    while time.monotonic() < deadline:
        supervisor = get_existing_supervisord_process(quiet=quiet, waiting_for_startup=True)
        if supervisor is not None:
            return supervisor
        time.sleep(interval_sec)
    return supervisor


def get_or_create_supervisord_process(daemonize=False):
    SOCK_FILE = get_sock_file()
    WORKERS_DIR = SOCK_FILE.parent / WORKERS_DIR_NAME

    supervisor = get_existing_supervisord_process()
    if supervisor is None:
        if os.environ.get("SUPERVISOR_SERVER_URL"):
            raise RuntimeError(f"Refusing to start a nested supervisord; inherited supervisor is unavailable at unix://{SOCK_FILE}")
        stop_existing_supervisord_process()
        supervisor = start_new_supervisord_process(daemonize=daemonize)

    if supervisor is None:
        raise RuntimeError("Failed to start supervisord or connect to it")
    supervisor.getPID()  # make sure it doesn't throw an exception

    (WORKERS_DIR / "initial_startup.conf").unlink(missing_ok=True)

    return supervisor


def start_worker(supervisor, daemon, lazy=False):
    existing = get_worker(supervisor, daemon["name"])
    if isinstance(existing, dict) and existing.get("statename") in ("STARTING", "RUNNING"):
        return existing
    return sync_supervisord_workers(supervisor, [(daemon, lazy)], prune=False).get(daemon["name"])


def _write_worker_log(line: str) -> None:
    # stderr may itself point to a full volume (including daemon server.log).
    # A failed copy must never reach the worker shutdown/interrupt path.
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except OSError:
        pass


def run_runner_worker(
    args: list[str],
    *,
    name: str = "worker_runner_once",
    interactive_interrupts: bool = False,
    keep_running=None,
    config=None,
    takeover_in_progress: Callable[[], bool] | None = None,
) -> int:
    from archivebox.config.common import get_config

    can_handle_sigint = threading.current_thread() is threading.main_thread()
    supervisor = get_or_create_supervisord_process(daemonize=False)
    worker = RUNNER_ONCE_WORKER(args, name=name)
    if interactive_interrupts and can_handle_sigint and sys.stdin.isatty() and (sys.stdout.isatty() or sys.stderr.isatty()):
        worker["environment"] += ',ARCHIVEBOX_INTERACTIVE_INTERRUPTS="1"'
    else:
        interactive_interrupts = False
    # Supervisord replaces the worker's standard streams with log pipes. Pass
    # this command's terminal explicitly so the shared live UI can still draw
    # there, including when supervisord was started by a different command.
    for stream in (sys.stderr, sys.stdout):
        if stream.isatty():
            worker["environment"] += f',ARCHIVEBOX_PROGRESS_TTY="{os.ttyname(stream.fileno())}"'
            break
    workers = [(worker, False)]

    from archivebox.plugins.services import plugin_service_workers

    services = plugin_service_workers(config if config is not None else get_config(), context="runner", supervisor=supervisor)
    workers = [(service, False) for service in services] + workers
    log_path = Path(worker["stdout_logfile"])
    if not log_path.is_absolute():
        log_path = CONSTANTS.DATA_DIR / log_path
    log_handle = writable_log_path(log_path).open()
    log_handle.seek(0, 2)
    started_workers = sync_supervisord_workers(supervisor, workers, prune=False)
    final_states = {"STOPPED", "EXITED", "FATAL", "UNKNOWN"}
    abort_forwarded = False
    pending_interrupts = 0
    force_worker_process = None
    initial_worker = started_workers.get(name)
    if isinstance(initial_worker, dict) and initial_worker.get("pid"):
        try:
            force_worker_process = psutil.Process(initial_worker["pid"])
        except psutil.NoSuchProcess:
            pass
    previous_sigint = signal.getsignal(signal.SIGINT)

    def queue_interrupt(_signum, _frame) -> None:
        nonlocal pending_interrupts
        if abort_forwarded:
            # The user already chose whole-crawl abort. A further Ctrl+C must
            # bypass both the 15s hook grace and any in-flight supervisor RPC.
            # The cached psutil object checks PID identity; only this named
            # add worker and its descendants are killed. Supervisord may belong
            # to a server, whose HTTP/daemon workers must survive and reclaim
            # ownership after this add exits.
            os.write(sys.stderr.fileno(), b"\n[!] Forcing aborted crawl to exit now.\n")
            worker_process = force_worker_process
            if worker_process is not None:
                try:
                    if worker_process.is_running() and worker_process.status() != psutil.STATUS_ZOMBIE:
                        descendants = worker_process.children(recursive=True)
                        for child in reversed(descendants):
                            try:
                                if child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                                    child.kill()
                            except psutil.Error:
                                pass
                        worker_process.kill()
                except psutil.Error:
                    pass
            os._exit(130)
        pending_interrupts += 1

    # This is a transport shield, not a competing pause/abort policy. Raising
    # KeyboardInterrupt inside an XML-RPC request leaves its reusable HTTP
    # connection half-sent (CannotSendRequest on the next call). Queue terminal
    # intent until a request boundary; abx-dl decides what each interrupt means.
    # SIGTERM/SIGHUP keep the enclosing shutdown handlers, so takeover/parent
    # loss still unwinds this owner. Restore SIGINT before returning to standby:
    # Ctrl+C there must exit add without signalling the replacement owner's work.
    if can_handle_sigint:
        signal.signal(signal.SIGINT, queue_interrupt)
    try:
        while True:
            while pending_interrupts:
                pending_interrupts -= 1
                proc = get_worker(supervisor, name)
                if proc is None or proc.get("statename") != "RUNNING":
                    raise KeyboardInterrupt
                try:
                    force_worker_process = psutil.Process(proc["pid"])
                except psutil.NoSuchProcess:
                    force_worker_process = None
                # Route by supervised name, never a cached PID that may have
                # been reused after takeover. Only this add's worker is targeted.
                supervisor.signalProcess(name, "SIGINT")
                if not interactive_interrupts:
                    abort_forwarded = True
                logger.info("[*] Forwarding Ctrl+C to the active crawl hook...")
            if keep_running is not None and not keep_running():
                try:
                    proc = get_worker(supervisor, name)
                    if proc is not None and proc.get("statename") not in final_states:
                        supervisor.stopProcess(name, False)
                except Fault:
                    pass
                return 1
            while True:
                line = log_handle.readline()
                if not line:
                    break
                if line.strip() == "ARCHIVEBOX_CRAWL_ABORTED":
                    # A user abort is terminal for this add command. A plain
                    # worker exit (including 130/143) can instead be takeover:
                    # in that case add must stay available to reclaim later.
                    # Do not infer intent from an exit code or kill a new
                    # owner merely because the old worker stopped.
                    abort_forwarded = True
                    continue
                if interactive_interrupts and line.startswith("ARCHIVEBOX_HOOK_INTERRUPTED "):
                    from abx_dl.services.process_service import ProcessService

                    prompt = json.loads(line.removeprefix("ARCHIVEBOX_HOOK_INTERRUPTED "))
                    interrupted_worker = get_worker(supervisor, name)
                    if interrupted_worker is None or interrupted_worker.get("statename") != "RUNNING":
                        continue

                    try:
                        interrupted_process = psutil.Process(interrupted_worker["pid"])
                    except psutil.NoSuchProcess:
                        continue
                    force_worker_process = interrupted_process

                    def prompt_is_active() -> bool:
                        # The reader temporarily restores immediate SIGINT so a
                        # second Ctrl+C can choose abort. Do not make XML-RPC
                        # requests under that handler: interrupting one corrupts
                        # its HTTP connection. psutil retains process identity
                        # (PID + start time), so takeover still withdraws a stale
                        # prompt even if the PID is reused, without touching the
                        # replacement owner or depending on a reusable socket.
                        try:
                            return interrupted_process.is_running() and interrupted_process.status() != psutil.STATUS_ZOMBIE
                        except psutil.NoSuchProcess:
                            return False

                    def mark_abort_chosen() -> None:
                        nonlocal abort_forwarded
                        # The key reader calls this before restoring terminal
                        # mode or returning to the XML-RPC transport. The next
                        # Ctrl+C can force this worker even in that gap. The
                        # synchronous prompt temporarily installs Python's
                        # default SIGINT handler; restore our force handler
                        # here, before its terminal/asyncio teardown can see
                        # another signal. The prompt context's final restore
                        # then installs the same handler idempotently.
                        abort_forwarded = True
                        if can_handle_sigint:
                            signal.signal(signal.SIGINT, queue_interrupt)

                    choice = ProcessService.on_InterruptedHookPrompt(
                        prompt["hook_name"],
                        render=not prompt["rendered"],
                        is_active=prompt_is_active,
                        on_abort=mark_abort_chosen,
                    )
                    raise_if_shutdown_requested()
                    if choice is None or not prompt_is_active():
                        continue
                    if choice == "abort":
                        # The reader normally recorded this at the keypress;
                        # retain the fallback for an inactive/closed prompt.
                        mark_abort_chosen()
                    supervisor.signalProcess(name, {"skip": "SIGUSR1", "retry": "SIGUSR2", "abort": "SIGINT"}[choice])
                    if choice != "abort":
                        abort_forwarded = False
                    continue
                _write_worker_log(line)
            proc = get_worker(supervisor, name, takeover_in_progress=takeover_in_progress)
            if proc is None:
                return 1
            if proc["statename"] in final_states:
                while True:
                    line = log_handle.readline()
                    if not line:
                        break
                    if line.strip() == "ARCHIVEBOX_CRAWL_ABORTED":
                        abort_forwarded = True
                        continue
                    _write_worker_log(line)
                if abort_forwarded:
                    raise KeyboardInterrupt
                if proc["statename"] in {"EXITED", "STOPPED"}:
                    return int(proc.get("exitstatus") or 0)
                return 1
            time.sleep(0.5)
    finally:
        if can_handle_sigint:
            signal.signal(signal.SIGINT, previous_sigint)
        log_handle.close()


def get_worker(supervisor, daemon_name, *, takeover_in_progress: Callable[[], bool] | None = None):
    try:
        return supervisor.getProcessInfo(daemon_name)
    except Fault as err:
        # BAD_NAME is expected when checking a worker before it has been created.
        if err.faultCode != 10:
            _warn_background_cleanup(f"Could not query supervisord worker {daemon_name}", err)
    except _SUPERVISORD_ERRORS as err:
        # A reset is expected only if a different foreground command now owns the runner.
        if isinstance(err, BrokenPipeError) or (
            isinstance(err, ConnectionResetError) and takeover_in_progress is not None and takeover_in_progress()
        ):
            logger.warning("Could not query supervisord worker %s: %s", daemon_name, err)
        else:
            _warn_background_cleanup(f"Could not query supervisord worker {daemon_name}", err)
    return None


def format_runtime_components(components: list[str] | tuple[str, ...]) -> str:
    return ", ".join(component for component in components if component)


def worker_runtime_component(worker_name: str) -> str | None:
    if worker_name in {"worker_storage", "worker_storage_previews", "worker_storage_catalog"}:
        return "storage"
    if worker_name in {"worker_runner", "worker_runner_watch"} or worker_name.startswith("worker_runner_"):
        return "orchestrator"
    if worker_name in {"worker_uvicorn", "worker_daphne", "worker_runserver", "worker_runserver_compatibility"}:
        return "server"
    from archivebox.config.common import get_config
    from archivebox.plugins.services import get_plugin_services

    service = get_plugin_services(get_config()).get(worker_name)
    return service["label"] if service else None


def runtime_components_for_worker_names(worker_names: set[str] | list[str] | tuple[str, ...]) -> list[str]:
    components = {component for name in worker_names if (component := worker_runtime_component(name)) is not None}
    return [
        component
        for component in (*_RUNTIME_COMPONENT_ORDER, *sorted(components - set(_RUNTIME_COMPONENT_ORDER)))
        if component in components
    ]


def active_supervisord_runtime_components(*, supervisor=None) -> list[str]:
    supervisor = supervisor or get_existing_supervisord_process(quiet=True)
    if supervisor is None:
        return []
    try:
        worker_names = {proc.get("name") for proc in supervisor.getAllProcessInfo() if proc.get("statename") in _ACTIVE_WORKER_STATES}
    except _SUPERVISORD_ERRORS:
        return []
    return runtime_components_for_worker_names({str(name) for name in worker_names if name})


def build_server_worker_plan(
    *,
    config,
    host: str,
    port: str,
    debug: bool,
    reload: bool,
    nothreading: bool,
    web_only: bool = False,
    supervisor=None,
):
    bind_url = f"http://{host}:{port}"

    server_worker = (
        RUNSERVER_WORKER(host=host, port=port, reload=reload, nothreading=nothreading) if debug else SERVER_WORKER(host=host, port=port)
    )
    if web_only:
        # A web replica needs the configured service clients. Skip local
        # service discovery before it can prepare daemons or claim storage.
        return [(server_worker, False)], [server_worker["stdout_logfile"]], ["server"]

    if debug:
        bg_workers: list[tuple[dict[str, Any], bool]] = (
            [(RUNNER_WORKER(), True), (RUNNER_WATCH_WORKER(bind_url), False)] if reload else [(RUNNER_WORKER(), False)]
        )
        log_files = ["logs/worker_runserver.log", "logs/worker_runner.log"]
        if reload:
            log_files.insert(1, "logs/worker_runner_watch.log")
    else:
        bg_workers = [(RUNNER_WORKER(), False)]
        log_files = ["logs/worker_uvicorn.log", "logs/worker_runner.log"]

    from archivebox.plugins.services import plugin_service_workers

    services = plugin_service_workers(config, context="server", supervisor=supervisor)
    from django.conf import settings

    from archivebox.plugins.updates import get_update_jobs

    # Only follow services managed by this supervisor. External services are
    # already shared and must not acquire competing local workers.
    managed = {service["name"] for service in services}
    for flag, jobs in get_update_jobs().items():
        for plugin, job in jobs.items():
            if job.get("follow") and job.get("service") in managed:
                name = f"{job['service']}_sync"
                command = [sys.executable, "-m", "archivebox.plugins.updates", plugin, flag]
                services.append(
                    {
                        **RUNNER_WORKER(),
                        "name": name,
                        "command": _shell_join(command),
                        "environment": archivebox_worker_environment(command, PYTHONUNBUFFERED="1"),
                        "stdout_logfile": f"logs/{name}.log",
                    },
                )

    # Manual uploads still need a worker to remove deleted remote files.
    if "archive_remote" in settings.STORAGES:
        from archivebox.misc.db import is_postgres
        from archivebox.storage.workers import storage_worker

        # A Process can hold only one upload claim. Large remote moves must
        # not occupy the process publishing new snapshots and deletions.
        services = [*services, storage_worker(), storage_worker(catalog=True)]
        # Only PostgreSQL publishes seal notifications to remote peers.
        if settings.ARCHIVE_STORAGE_UPLOAD and is_postgres():
            services.append(storage_worker(previews=True))
    workers = [(server_worker, False), *((worker, False) for worker in services), *bg_workers]
    log_files.extend(str(worker["stdout_logfile"]) for worker in services)
    components = runtime_components_for_worker_names([worker["name"] for worker, _lazy in workers])
    return workers, log_files, components


def stop_worker(supervisor, daemon_name):
    proc = get_worker(supervisor, daemon_name)

    for _ in range(10):
        if not proc:
            # worker does not exist (was never running or configured in the first place)
            return True

        # See process state diagram here: http://supervisord.org/subprocess.html
        if proc["statename"] == "STOPPED":
            # worker was configured but has already stopped for some reason
            supervisor.removeProcessGroup(daemon_name)
            return True
        else:
            # worker was configured and is running, stop it now
            supervisor.stopProcessGroup(daemon_name)

        # wait 500ms and then re-check to make sure it's really stopped
        time.sleep(0.5)
        proc = get_worker(supervisor, daemon_name)

    raise RuntimeError(f"Failed to stop worker {daemon_name}!")


def tail_multiple_worker_logs(log_files: list[str], follow=True, proc=None, keep_running=None):
    """Tail multiple log files simultaneously, interleaving their output.

    Args:
        log_files: List of log file paths to tail
        follow: Whether to keep following (True) or just read existing content (False)
        proc: Optional subprocess.Popen object - stop tailing when this process exits
    """
    import re

    file_handles = []
    for log_file in log_files:
        log_path = CONSTANTS.DATA_DIR / log_file
        try:
            if not log_path.exists():
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.touch()
            f = log_path.open()
            # Seek to end - only show NEW logs from now on, not old logs
            f.seek(0, 2)  # Go to end

            file_handles.append((log_path, f, os.fstat(f.fileno())))
            logger.info(f"    [tailing {log_path.name}]")
        except OSError as e:
            logger.warning("Could not open %s: %s", log_path, e)

    # The same loop owns foreground worker lifetime. Missing logs must
    # never look like a request to stop a healthy server.
    if not file_handles and proc is None and keep_running is None:
        return

    # Log display needs a short refresh interval, but each ownership check
    # queries the database and validates OS processes. Check leadership once
    # per second even when workers continuously produce log output.
    next_ownership_check = 0.0
    try:
        while follow:
            raise_if_shutdown_requested()
            now = time.monotonic()
            if keep_running is not None and now >= next_ownership_check:
                try:
                    if not keep_running():
                        logger.info("[newer ArchiveBox process is now running the orchestrator and server]")
                        return "transferred"
                except DatabaseError as error:
                    from django.db import connection
                    from archivebox.core.recovery_util import is_postgres_disconnect

                    # Losing a session during failover is not a takeover.
                    # Keep existing workers alive and let the next ownership
                    # poll connect to the new primary before deciding.
                    if not is_postgres_disconnect(error):
                        raise
                    connection.close()
                next_ownership_check = time.monotonic() + 1.0

            # Check if the monitored process has exited
            if proc is not None and proc.poll() is not None:
                logger.info(f"[server process exited with code {proc.returncode}]")
                return "exited"

            had_output = False
            # Read ALL available lines from all files (not just one per iteration)
            for index, (log_path, f, file_stat) in enumerate(file_handles):
                while True:
                    # A noisy worker may never reach EOF; shutdown must not
                    # depend on returning to the outer poll loop.
                    raise_if_shutdown_requested()
                    line = f.readline()
                    if not line:
                        try:
                            if os.path.samestat(file_stat, log_path.stat()):
                                break
                            replacement = log_path.open()
                        except OSError:
                            # The replacement may be missing or inaccessible
                            # during rotation. Keep following the existing file.
                            break

                        with ExitStack() as opening:
                            opening.callback(replacement.close)
                            replacement_stat = os.fstat(replacement.fileno())
                            if os.path.samestat(file_stat, replacement_stat):
                                break

                            # Keep lines written to the old inode after the first EOF.
                            line = f.readline()
                            if not line:
                                file_handles[index] = (log_path, replacement, replacement_stat)
                                opening.pop_all()
                                f.close()
                                f, file_stat = replacement, replacement_stat
                                continue
                    had_output = True
                    # Strip ANSI codes if present (supervisord does this but just in case)
                    line_clean = re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip())
                    if line_clean:
                        _write_worker_log(line_clean + "\n")

            # Small sleep to avoid busy-waiting (only when no output)
            if not had_output:
                time.sleep(0.05)

    except (KeyboardInterrupt, SystemExit, OSError):
        return "interrupted"  # Let the caller handle the cleanup message
    finally:
        # Close all file handles
        for _, f, _ in file_handles:
            try:
                f.close()
            except OSError as err:
                _warn_background_cleanup("Could not close worker log file", err)
    return "stopped"


_PROC_ACCESS_EXCEPTIONS = (
    psutil.NoSuchProcess,
    psutil.AccessDenied,
    psutil.ZombieProcess,
    PermissionError,
    SystemError,
)
_PROC_INFO_EXCEPTIONS = (IndexError, *_PROC_ACCESS_EXCEPTIONS)


def _proc_cmdline(proc: psutil.Process) -> list[str]:
    try:
        return proc.cmdline()
    except _PROC_ACCESS_EXCEPTIONS:
        return []
    except OSError as error:
        # macOS may return zero bytes and no errno for a disappearing
        # process during sysctl(KERN_PROCARGS2). It has no usable command.
        if sys.platform == "darwin" and error.errno == 0:
            return []
        raise


def _is_supervisord_process(proc: psutil.Process | None) -> bool:
    if proc is None:
        return False
    cmdline = _proc_cmdline(proc)
    return any(Path(part).name in ("supervisord", "supervisord.py") for part in cmdline)


def _has_live_archivebox_parent(proc: psutil.Process | None) -> bool:
    try:
        parent = proc.parent() if proc else None
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    if parent is None or parent.pid <= 1:
        return False
    cmdline = _proc_cmdline(parent)
    return any("archivebox" in part for part in cmdline)


def _terminate_process_tree(root: psutil.Process, *, timeout: float = 2.0) -> None:
    try:
        children = root.children(recursive=True)
    except psutil.NoSuchProcess:
        return
    try:
        root.terminate()
    except psutil.NoSuchProcess:
        return
    for child in children:
        try:
            child.terminate()
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs([root, *children], timeout=timeout)
    for proc in alive:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=timeout)


def _service_listeners(host: str, port: int, process_name: str) -> list[psutil.Process]:
    listeners = []
    for proc in psutil.process_iter():
        command = _proc_cmdline(proc)
        if not command or Path(command[0]).name != process_name:
            continue
        try:
            connections = proc.net_connections(kind="tcp")
        except _PROC_ACCESS_EXCEPTIONS:
            continue
        for conn in connections:
            if conn.status != psutil.CONN_LISTEN or not conn.laddr or conn.laddr.port != port:
                continue
            addr = str(conn.laddr.ip)
            if host in {"0.0.0.0", "::", addr} or addr in {"0.0.0.0", "::"}:
                listeners.append(proc)
                break
    return listeners


def stop_stale_service_processes(worker, *, supervisor_pid: int | None) -> None:
    service = worker.get("service", {})
    process_name = service.get("process_name")
    identity = service.get("identity", ())
    if not process_name:
        return
    host, port = service.get("bind") or (None, None)
    stale = []
    # Fetch attributes inside the per-process guard. Eager process_iter
    # can abort the entire scan if a process exits during KERN_PROCARGS2.
    for proc in psutil.process_iter():
        try:
            if not identity or proc.pid == os.getpid():
                continue
            cmdline = _proc_cmdline(proc)
            if not cmdline or Path(cmdline[0]).name != process_name or not all(part in cmdline for part in identity):
                continue
            if proc.ppid() != supervisor_pid:
                stale.append(proc)
        except _PROC_INFO_EXCEPTIONS:
            continue

    if host is not None and port is not None:
        for proc in _service_listeners(host, port, process_name):
            try:
                proc_ppid = proc.ppid()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if proc.pid == os.getpid() or proc_ppid == supervisor_pid:
                continue
            try:
                supervisor = proc.parent()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                supervisor = None
            if supervisor is not None and _is_supervisord_process(supervisor) and not _has_live_archivebox_parent(supervisor):
                stale.append(supervisor)
            elif proc_ppid <= 1:
                stale.append(proc)

    if not stale:
        return
    target = f"{host}:{port}" if host and port else ", ".join(identity)
    logger.info(f"[*] Taking over stale {service['label']} service(s) using {target}...")
    for proc in {proc.pid: proc for proc in stale}.values():
        _terminate_process_tree(proc)


def start_server_workers(
    host="0.0.0.0",
    port="5797",
    daemonize=False,
    debug=False,
    reload=False,
    nothreading=False,
    keep_running=None,
    should_stop_supervisord=None,
    resumed_from_pid=None,
    on_started: Callable[[], None] | None = None,
    *,
    startup_operation: AbstractContextManager[None],
    web_only: bool = False,
):
    from archivebox.config.common import get_config

    shutdown_state = None
    tail_result = "stopped"
    # A real takeover regression sent SIGTERM after a standby server resumed,
    # while it was still syncing workers. Immediate exceptions can interrupt
    # subprocess polling or waits during startup and cleanup, so keep the
    # existing cooperative policy active for the whole foreground lifecycle.
    # Daemon startup retains its existing signal policy.
    with ExitStack() as shutdown_context:
        if not daemonize:
            shutdown_state = shutdown_context.enter_context(foreground_shutdown_signals(raise_on_first_signal=False))
        try:
            with startup_operation:
                require_server_worker_memory()
                config = get_config()
                supervisor = get_or_create_supervisord_process(daemonize=daemonize)
                workers, log_files, components = build_server_worker_plan(
                    config=config,
                    host=host,
                    port=port,
                    debug=debug,
                    reload=reload,
                    nothreading=nothreading,
                    web_only=web_only,
                    supervisor=supervisor,
                )
                component_list = format_runtime_components(components)
                if resumed_from_pid:
                    logger.info(
                        "[*] Other newer archivebox process "
                        f"(pid={resumed_from_pid}) exited, taking over {component_list} in this process again...",
                    )
                else:
                    logger.info(f"[*] Starting {component_list} in this process (pid={os.getpid()})...")

                sync_supervisord_workers(supervisor, workers, prune=True)
                if on_started is not None:
                    on_started()

            if daemonize:
                return None

            from django.db import connections

            try:
                # Finish the current startup operation before honoring a
                # shutdown received during supervisor/worker synchronization.
                # The tail also checks intent between operations, including
                # while draining busy logs. Cleanup remains synchronous.
                raise_if_shutdown_requested()
                connections.close_all()
                # Tail worker logs while supervisord runs.
                logger.info("Tailing worker logs (Ctrl+C to stop)...")
                tail_result = tail_multiple_worker_logs(
                    log_files=log_files,
                    follow=True,
                    proc=_supervisord_proc,  # Stop tailing when supervisord exits
                    keep_running=keep_running,
                )
            except (KeyboardInterrupt, OSError):
                if shutdown_state is None or not shutdown_state.signal_name:
                    logger.info("[🛑] Got CTRL+C, stopping gracefully...")
            except SystemExit:
                pass
            except BaseException as e:
                logger.exception("Got %s exception, stopping gracefully...", e.__class__.__name__)
        finally:
            if not daemonize:
                signal_shutdown_requested = bool(shutdown_state and shutdown_state.signal_name)
                stop_owned = signal_shutdown_requested or should_stop_supervisord is None or should_stop_supervisord()
                # The ownership callback can itself receive the first signal.
                signal_shutdown_requested = bool(shutdown_state and shutdown_state.signal_name)
                if stop_owned or signal_shutdown_requested:
                    # A standby parent must never tear down the replacement
                    # leader's services. Signals stop only our own Popen child,
                    # even if leadership changed; they avoid DB exit writes.
                    with foreground_shutdown_phase("owned supervisor cleanup", enabled=signal_shutdown_requested):
                        stop_own_supervisord_process(record_exit=not signal_shutdown_requested)
    # A signal can arrive during the final ownership/process-exit check. Do not
    # send the outer server loop back into standby or restart after shutdown.
    return "interrupted" if shutdown_state and shutdown_state.signal_name else tail_result
