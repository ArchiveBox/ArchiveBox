__package__ = "archivebox.workers"

import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from xmlrpc.client import Error as XmlRpcError

from archivebox.config import CONSTANTS
from archivebox.config.paths import get_or_create_working_tmp_dir

from django_supervisord_takeover.supervisord_util import (
    Supervisord,
    worker_environment,
    stop_stale_service_processes,
)
from archivebox.config.permissions import ARCHIVEBOX_USER

logger = logging.getLogger(__name__)

_ACTIVE_WORKER_STATES = {"STARTING", "RUNNING", "BACKOFF"}
_RUNTIME_COMPONENT_ORDER = ("orchestrator", "server")
_SUPERVISORD_ERRORS = (XmlRpcError, OSError, RuntimeError, TimeoutError)
MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES = 256 * 1024 * 1024
MIN_DEPENDENCY_INSTALL_AVAILABLE_MEMORY_BYTES = MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES


managers: dict[Path, Supervisord] = {}


def supervisord(data_dir: Path | None = None) -> Supervisord:
    data_dir = data_dir or CONSTANTS.DATA_DIR
    if data_dir in managers:
        return managers[data_dir]

    # Resolve Django models and the collection's writable runtime directory
    # only when a command needs Supervisor. The same owner must reap the child.
    from archivebox.machine.models import Machine, Process

    runtime_dir = get_or_create_working_tmp_dir(autofix=True, quiet=False)
    assert runtime_dir, "Failed to find or create a writable TMP_DIR!"
    manager = ArchiveBoxSupervisord(
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        logs_dir=CONSTANTS.LOGS_DIR,
        machine_model=Machine,
        process_model=Process,
        process_timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
        supervisor_type=Process.TypeChoices.SUPERVISORD,
        user=ARCHIVEBOX_USER,
        daemon_child=bool(os.environ.get("ARCHIVEBOX_SERVER_DAEMON_CHILD")),
        worker_log_base_dir_env="DATA_DIR",
        environment={"IS_SUPERVISORD_PARENT": "true", "COLUMNS": "200", "DATA_DIR": str(data_dir), "TMP_DIR": str(runtime_dir)},
        stop_stale_service_processes=partial(stop_stale_service_processes, parent_command="archivebox"),
    )
    return managers.setdefault(data_dir, manager)


def _require_available_memory(operation: str, idle_message: str, available_bytes: int | None, required_bytes: int) -> None:
    if available_bytes is None:
        from archivebox.workers.resource_admission import resource_admission

        # Use the worker's cgroup and disk-backed swap accounting. Startup
        # has its own threshold, so do not also reserve memory for tasks.
        available_bytes = resource_admission.memory_headroom()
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
    _require_available_memory(
        "start ArchiveBox",
        "    No server, runner, or plugin workers were started.",
        available_bytes,
        MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES,
    )


def require_dependency_install_memory(available_bytes: int | None = None) -> None:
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


def RUNNER_WORKER(*, maintenance_only=False):
    name = "worker_maintenance" if maintenance_only else "worker_runner"
    command = archivebox_cmd("run", "--daemon")
    if maintenance_only:
        command.append("--maintenance-only")
    return {
        "name": name,
        "command": shlex.join(command),
        "autostart": "false",
        "autorestart": "true",
        # Mark the long-lived runner child so its own SIGINT/SIGTERM path exits
        # with a signal code instead of running foreground server cleanup. That
        # keeps "kill just archivebox run --daemon" as a worker restart event;
        # only killing the parent server or supervisord should stop the stack.
        "environment": worker_environment(command, PYTHONUNBUFFERED="1", COLUMNS="200", ARCHIVEBOX_RUNNER_DAEMON="1"),
        "stopasgroup": "true",
        "killasgroup": "true",
        "stopwaitsecs": "30",
        "stdout_logfile": f"logs/{name}.log",
        "redirect_stderr": "true",
    }


def RUNNER_ONCE_WORKER(args, name="worker_runner_once"):
    command = archivebox_cmd("run", "--no-stdin", *args)
    return {
        **RUNNER_WORKER(),
        "name": name,
        "command": shlex.join(command),
        # One-shot foreground jobs are awaited by the command that launched them,
        # so they keep the normal cooperative shutdown path instead of the daemon
        # marker that tells supervisord to restart an independently killed worker.
        "environment": worker_environment(command, PYTHONUNBUFFERED="1", COLUMNS="200"),
        "autorestart": "false",
        "stopwaitsecs": "1",
        "stdout_logfile": f"logs/{name}.log",
    }


def RUNNER_WATCH_WORKER():
    command = archivebox_cmd("manage", "runner_watch")
    return {
        "name": "worker_runner_watch",
        "command": shlex.join(command),
        "environment": worker_environment(command),
        "autostart": "false",
        "autorestart": "true",
        "stdout_logfile": "logs/worker_runner_watch.log",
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
        "command": shlex.join(command),
        # Django's short-lived request threads otherwise leave many glibc
        # arenas retaining freed preview/SQLite buffers after requests finish.
        # Set before exec: changing os.environ inside Python is too late.
        "environment": worker_environment(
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
        environment["ARCHIVEBOX_AUTORELOAD"] = "1"

    return {
        "name": "worker_runserver",
        "command": shlex.join(command),
        "environment": worker_environment(command, **environment),
        "autostart": "false",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stopwaitsecs": "1",
        "stdout_logfile": "logs/worker_runserver.log",
        "redirect_stderr": "true",
    }


def enable_allauth() -> None:
    # Web workers skip the CLI's startup migrations. Keep serving if setup fails.
    if supervisor := supervisord().get_existing_supervisord_process(quiet=True):
        subprocess.run(archivebox_cmd("manage", "migrate", "--noinput"), check=True, timeout=60)
        # Only the multiprocess manager handles HUP. Supervisor replaces a single worker on exit.
        supervisor.signalProcess("worker_uvicorn", "SIGTERM" if os.environ.get("WEB_CONCURRENCY") == "1" else "SIGHUP")


def _runner_input_hashes() -> dict[str, str]:
    from hashlib import sha256

    from archivebox.config.common import _archivebox_config_input_names, _LEGACY_CONFIG_ALIASES
    from archivebox.config.configset import RUNTIME_REPORTING_CONFIG_KEYS
    from archivebox.plugins.discovery import plugins

    # Supervisor may belong to a server or an earlier add. Preserve raw aliases,
    # explicit empties and removals without promoting saved settings to env vars.
    # Supervisor owns the worker's executable search path and runtime directory.
    keys = _archivebox_config_input_names() | plugins.input_names | _LEGACY_CONFIG_ALIASES.keys() | {"PUBLIC_SNAPSHOTS"}
    keys -= RUNTIME_REPORTING_CONFIG_KEYS | {"PATH", "TMP_DIR"}
    return {key: sha256(os.fsencode(value)).hexdigest() for key, value in os.environ.items() if key.upper() in keys}


class ArchiveBoxSupervisord(Supervisord):
    def create_supervisord_config(self, log_file: Path):
        super().create_supervisord_config(log_file)
        # Compose shares the socket across PID namespaces. Only the launching
        # process can observe the inherited inputs. Record fingerprints beside
        # the socket before it opens, without persisting any setting values.
        with tempfile.NamedTemporaryFile(mode="w", dir=self.runtime_dir, delete=False) as stream:
            json.dump(_runner_input_hashes(), stream)
        os.replace(stream.name, self.runtime_dir / "supervisord.env.json")


@contextmanager
def _runner_environment(runtime_dir: Path, worker):
    inherited = json.loads((runtime_dir / "supervisord.env.json").read_text())
    current = _runner_input_hashes()
    changes = {key: os.environ.get(key) for key in inherited.keys() | current.keys() if inherited.get(key) != current.get(key)}
    if not changes:
        yield
        return

    # Program files are readable in the worker admin. Only a reference to the
    # private file belongs there. Close it before launch and clean up failed starts.
    with tempfile.NamedTemporaryFile(mode="w", dir=runtime_dir, prefix="archivebox-runner-", delete_on_close=False) as stream:
        json.dump(changes, stream)
        stream.close()
        worker["environment"] += f",ARCHIVEBOX_RUNNER_ENV={json.dumps(stream.name)}"
        yield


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
    supervisor = supervisord().get_or_create_supervisord_process(daemonize=False)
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

    from archivebox.plugins.services import plugin_service_workers

    services = plugin_service_workers(config if config is not None else get_config(), context="runner", supervisor=supervisor)

    def interrupt_prompt(line, is_active, on_abort):
        from abx_dl.services.process_service import ProcessService

        prompt = json.loads(line)
        return ProcessService.on_InterruptedHookPrompt(
            prompt["hook_name"],
            render=not prompt["rendered"],
            is_active=is_active,
            on_abort=on_abort,
        )

    with _runner_environment(supervisord().runtime_dir, worker):
        return supervisord().run_worker(
            supervisor,
            worker,
            services=services,
            keep_running=keep_running,
            takeover_in_progress=takeover_in_progress,
            abort_marker="ARCHIVEBOX_CRAWL_ABORTED",
            prompt_prefix="ARCHIVEBOX_HOOK_INTERRUPTED ",
            interrupt_prompt=interrupt_prompt if interactive_interrupts else None,
            force_exit_message=b"\n[!] Forcing aborted crawl to exit now.\n",
            interrupt_message="[*] Forwarding Ctrl+C to the active crawl hook...",
        )


def format_runtime_components(components: list[str] | tuple[str, ...]) -> str:
    return ", ".join(component for component in components if component)


def worker_runtime_component(worker_name: str) -> str | None:
    if worker_name in {"worker_storage", "worker_storage_catalog"}:
        return "storage"
    if worker_name in {"worker_runner", "worker_runner_watch", "worker_maintenance"} or worker_name.startswith("worker_runner_"):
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
    supervisor = supervisor or supervisord().get_existing_supervisord_process(quiet=True)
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
    server_worker = (
        RUNSERVER_WORKER(host=host, port=port, reload=reload, nothreading=nothreading) if debug else SERVER_WORKER(host=host, port=port)
    )
    if web_only:
        # A web replica needs the configured service clients. Skip local
        # service discovery before it can prepare daemons or claim storage.
        return [(server_worker, False)], [server_worker["stdout_logfile"]], ["server"]

    if debug:
        bg_workers: list[tuple[dict[str, Any], bool]] = (
            [(RUNNER_WORKER(), True), (RUNNER_WATCH_WORKER(), False)] if reload else [(RUNNER_WORKER(), False)]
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

    # Only the supervisor that owns a service should scan it. External
    # indexes may already be maintained by a different machine.
    managed = " ".join(service["name"] for service in services)
    # Keep slow directory walks and deletion off the capture runner's
    # process and claim. Web-only replicas returned before this point.
    maintenance = RUNNER_WORKER(maintenance_only=True)
    maintenance["environment"] += f",ARCHIVEBOX_MANAGED_SERVICES={json.dumps(managed)}"
    bg_workers.append((maintenance, False))
    log_files.append(maintenance["stdout_logfile"])

    # Manual uploads still need a worker to remove deleted remote files.
    if "archive_remote" in settings.STORAGES:
        from archivebox.storage.workers import storage_worker

        # A Process can hold only one upload claim. Large remote moves must
        # not occupy the process publishing new snapshots and deletions.
        services = [*services, storage_worker(), storage_worker(catalog=True)]
    workers = [(server_worker, False), *((worker, False) for worker in services), *bg_workers]
    log_files.extend(str(worker["stdout_logfile"]) for worker in services)
    components = runtime_components_for_worker_names([worker["name"] for worker, _lazy in workers])
    return workers, log_files, components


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

    def worker_plan(supervisor):
        config = get_config()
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

        return workers, log_files

    return supervisord().start_workers(
        worker_plan,
        daemonize=daemonize,
        keep_running=keep_running,
        should_stop_supervisord=should_stop_supervisord,
        on_started=on_started,
        before_start=require_server_worker_memory,
        startup_operation=startup_operation,
    )
