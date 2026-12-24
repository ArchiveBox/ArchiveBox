"""Coordinate local foreground processes without pretending to provide a distributed lock.

Process rows can only prove PID liveness within the local namespace.
Enforce one active runner per (Machine, DATA_DIR). Independent runners on
other machines coordinate through per-crawl claims in crawls.locks.

These helpers only hand local supervisord/runner ownership between CLI parents.
They must not hold database transactions or filesystem locks while work runs.
"""

from __future__ import annotations

import time
import sys
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from django.db import IntegrityError
from django.utils import timezone
from archivebox.config import CONSTANTS
from archivebox.config.common import rprint

RUNNER_ACTIVE_WORKER_TYPE = "worker_runner"
RUNNER_WAITING_WORKER_TYPE = "runner_waiting"
RUNNER_GATE_WORKER_TYPES = (RUNNER_ACTIVE_WORKER_TYPE, RUNNER_WAITING_WORKER_TYPE, "")


def current_command(process_type: str, *, data_dir: str | Path, url: str | None = None, worker_type: str | None = None):
    from archivebox.machine.models import Process

    proc = Process.current()
    proc.mark_running(
        process_type=process_type,
        pwd=str(data_dir),
        url=url,
        timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
        **({"worker_type": worker_type} if worker_type is not None else {}),
    )
    return proc


def runtime_stack_owner(*, data_dir: str | Path, exclude_id=None):
    """Return the live local parent allowed to own the server runtime stack."""
    from archivebox.machine.models import Machine, Process

    machine = Machine.current()
    base_qs = Process.objects.filter(
        machine=machine,
        status=Process.StatusChoices.RUNNING,
        pwd=str(data_dir),
        process_type__in=(Process.TypeChoices.SERVER, Process.TypeChoices.ORCHESTRATOR),
    )
    if exclude_id is not None:
        base_qs = base_qs.exclude(id=exclude_id)

    # Polling ownership only needs identity/liveness fields. Historical log
    # bodies can be large; leave them deferred until a caller actually asks.
    base_qs = base_qs.defer("stdout", "stderr")
    for qs in (
        # Only server parents own HTTP runtime leadership. Foreground add/update
        # commands can own runner/plugin services components, but server startup must never
        # wait behind them before binding Daphne.
        base_qs.filter(process_type=Process.TypeChoices.SERVER),
        # A foreground `archivebox run` process is allowed to own the runtime
        # stack when no server/add parent is alive. A runner launched by
        # supervisord is only a child worker; after its parent is killed it must
        # not keep stealing leadership from the next foreground command.
        base_qs.filter(process_type=Process.TypeChoices.ORCHESTRATOR).exclude(parent__process_type=Process.TypeChoices.SUPERVISORD),
    ):
        for proc in qs.order_by("-created_at", "-modified_at").paged_iterator(chunk_size=50):
            if proc.is_running:
                return proc
            proc.mark_exited(exit_code=proc.exit_code if proc.exit_code is not None else 0)
    return None


def command_owns_runtime_stack(command, *, data_dir: str | Path) -> bool:
    owner = runtime_stack_owner(data_dir=data_dir)
    return bool(owner and owner.id == command.id)


def foreground_runner_owner(*, data_dir: str | Path, exclude_id=None):
    """Return the newest live local parent allowed to borrow runner/plugin services."""
    from django.db.models import Q

    from archivebox.machine.models import Machine, Process

    machine = Machine.current()
    qs = Process.objects.filter(
        machine=machine,
        status=Process.StatusChoices.RUNNING,
        pwd=str(data_dir),
    ).filter(
        Q(process_type__in=(Process.TypeChoices.SERVER, Process.TypeChoices.ADD, Process.TypeChoices.UPDATE))
        # A direct `run` owns its own hooks, just as add/update own theirs via
        # a supervised one-shot worker. Respawning the server daemon must not
        # steal the gate back from that newer foreground command. Supervised
        # runner children cannot elect themselves above their parent command.
        | (Q(process_type=Process.TypeChoices.ORCHESTRATOR) & ~Q(parent__process_type=Process.TypeChoices.SUPERVISORD)),
    )
    if exclude_id is not None:
        qs = qs.exclude(id=exclude_id)
    for proc in qs.defer("stdout", "stderr").order_by("-created_at", "-modified_at").paged_iterator(chunk_size=50):
        if proc.is_running:
            return proc
        proc.mark_exited(exit_code=proc.exit_code if proc.exit_code is not None else 0)
    return None


def command_owns_foreground_runner(command, *, data_dir: str | Path) -> bool:
    owner = foreground_runner_owner(data_dir=data_dir)
    return bool(owner and owner.id == command.id)


RUNTIME_STACK_STARTING = "start_server_workers"
# Keep the persisted marker recognizable to a server taking over during a rolling upgrade.
FOREGROUND_UPDATE = "extract"


def runtime_stack_starting(*, data_dir: str | Path) -> bool:
    owner = runtime_stack_owner(data_dir=data_dir)
    return bool(owner and owner.worker_type == RUNTIME_STACK_STARTING)


@contextmanager
def foreground_update(command):
    # Publish before checking leadership: takeover must see work already admitted,
    # and an update starting after takeover must not use the old services.
    previous_worker_type = command.worker_type
    command.worker_type = FOREGROUND_UPDATE
    command.save(update_fields=["worker_type"])
    try:
        yield
    finally:
        command.worker_type = previous_worker_type
        command.save(update_fields=["worker_type"])


def wait_for_foreground_update(*, data_dir: str | Path, timeout: float) -> None:
    from archivebox.core.shutdown_util import raise_if_shutdown_requested
    from archivebox.machine.models import Machine, Process

    active = Process.objects.filter(
        machine=Machine.current(),
        process_type=Process.TypeChoices.UPDATE,
        status=Process.StatusChoices.RUNNING,
        worker_type=FOREGROUND_UPDATE,
        pwd=str(data_dir),
    ).defer("stdout", "stderr")
    deadline = time.monotonic() + timeout
    while any(process.is_running for process in active.iterator()):
        raise_if_shutdown_requested()
        if time.monotonic() >= deadline:
            raise RuntimeError("Foreground update did not release plugin services before server takeover")
        time.sleep(0.05)


def remote_runner_active() -> bool:
    """An offline collection operation also needs the other runners to stop."""
    return remote_runner_machines().exists()


def remote_runner_machines():
    from datetime import timedelta

    from django.db.models.functions import Now

    from archivebox.machine.models import Machine, Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # Only the owner can check its PID namespace. A crashed container may
    # leave RUNNING rows behind, so require a recent database heartbeat.
    return (
        Process.objects.filter(
            process_type=Process.TypeChoices.ORCHESTRATOR,
            worker_type=RUNNER_ACTIVE_WORKER_TYPE,
            status=Process.StatusChoices.RUNNING,
            modified_at__gt=Now() - timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
        )
        .exclude(machine_id=Machine.current().pk)
        .values("machine_id")
        .distinct()
    )


def live_runner_processes(*, data_dir: str | Path):
    """Return locally verifiable runners and warn about unsupported overlap.

    A Process row from another machine is observability only: its PID cannot be
    checked or signalled here, so it neither joins the local election nor gets
    mutated. A row for this same Machine from another PID namespace represents
    a previous sequential container under the supported model; warn, retire the
    unreachable row, and let the new container continue.
    """
    from archivebox.machine.models import Machine, Process
    from archivebox.misc.db import uses_crawl_claims

    machine = Machine.current()
    Process.cleanup_stale_running(machine=machine)
    qs = Process.objects.filter(
        status=Process.StatusChoices.RUNNING,
        process_type=Process.TypeChoices.ORCHESTRATOR,
        worker_type__in=RUNNER_GATE_WORKER_TYPES,
        pwd=str(data_dir),
    )
    foreign_machine_exists = not uses_crawl_claims() and qs.exclude(machine=machine).exists()
    qs = qs.filter(machine=machine)
    live = []
    foreign_namespace_ids = []
    for process in qs.order_by("started_at", "created_at").paged_iterator(chunk_size=20):
        if not process.shares_pid_namespace:
            foreign_namespace_ids.append(process.id)
            continue
        if process.is_running:
            live.append(process)
    if foreign_machine_exists or foreign_namespace_ids:
        rprint(
            "[bold yellow]WARNING: Multiple orchestrators sharing a single collection is not officially supported! "
            "Corruption may occur if you run two ArchiveBox workers on the same collection at once.[/bold yellow]",
            file=sys.stderr,
            soft_wrap=True,
        )
    if foreign_namespace_ids:
        now = timezone.now()
        Process.objects.filter(id__in=foreign_namespace_ids, status=Process.StatusChoices.RUNNING).update(
            status=Process.StatusChoices.EXITED,
            exit_code=0,
            ended_at=now,
            retry_at=None,
            modified_at=now,
        )
    return live


def enter_single_runner_gate(command, *, data_dir: str | Path, graceful_timeout: float = 5.0) -> bool:
    """
    Admit one active runner for this Machine and DATA_DIR using Process rows.

    The current process is a real OS process while it waits, so we keep its
    Process row RUNNING but mark worker_type=runner_waiting. Only the process
    that wins takeover is promoted to worker_type=worker_runner, which is
    protected by a partial unique DB constraint scoped to (Machine, DATA_DIR).
    Older locally verifiable runners are terminated and fully waited out before
    promotion, so runner work never overlaps on one machine. Foreign machines
    are intentionally outside this gate.
    """
    from archivebox.machine.models import Process

    command.mark_running(
        process_type=Process.TypeChoices.ORCHESTRATOR,
        worker_type=RUNNER_WAITING_WORKER_TYPE,
        pwd=str(data_dir),
        timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
    )
    while True:
        runners = live_runner_processes(data_dir=data_dir)
        if all(process.id != command.id for process in runners):
            command.refresh_from_db()
            command.mark_running(
                process_type=Process.TypeChoices.ORCHESTRATOR,
                worker_type=RUNNER_WAITING_WORKER_TYPE,
                pwd=str(data_dir),
                timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
            )
            runners = live_runner_processes(data_dir=data_dir)

        newest = max(runners, key=lambda process: (process.started_at or process.created_at, process.created_at, str(process.id)))
        if newest.id != command.id:
            rprint(
                f"[yellow][*] Newer ArchiveBox runner pid={newest.pid} is taking over; exiting this runner.[/yellow]",
                file=sys.stderr,
            )
            return False

        older_runners = [process for process in runners if process.id != command.id]
        if older_runners:
            for process in older_runners:
                rprint(f"[yellow][*] Stopping older ArchiveBox runner process (pid={process.pid})...[/yellow]", file=sys.stderr)
                process.kill_tree(graceful_timeout=graceful_timeout)
            time.sleep(0.1)
            continue

        try:
            command.mark_running(
                process_type=Process.TypeChoices.ORCHESTRATOR,
                worker_type=RUNNER_ACTIVE_WORKER_TYPE,
                pwd=str(data_dir),
                timeout=CONSTANTS.MAX_HOOK_RUNTIME_SECONDS,
            )
            return True
        except IntegrityError:
            # A hard-killed runner may leave the unique active-runner row behind.
            # The next loop starts by proving each RUNNING Process row still maps
            # to a live OS process, then marks dead rows EXITED before retrying.
            command.refresh_from_db()
            time.sleep(0.1)


def standby_until_runtime_stack_needed(command, *, data_dir: str | Path, interval: float = 2.0) -> dict[str, object]:
    from archivebox.machine.models import Process
    from archivebox.workers.supervisord_util import active_supervisord_runtime_components, reap_foreground_supervisord_process

    announced = False
    previous_owner_pid = None
    while not command_owns_runtime_stack(command, data_dir=data_dir):
        reap_foreground_supervisord_process()
        if not announced:
            owner = runtime_stack_owner(data_dir=data_dir)
            owner_pid = owner.pid if owner else "unknown"
            try:
                component_names = list(active_supervisord_runtime_components())
            except Exception:
                component_names = []
            if not component_names and owner is not None:
                if owner.process_type == Process.TypeChoices.SERVER:
                    component_names = ["orchestrator", "server"]
                elif owner.process_type == Process.TypeChoices.ORCHESTRATOR:
                    component_names = ["orchestrator"]
            components = ", ".join(dict.fromkeys(component_names)) or "runtime stack"
            previous_owner_pid = owner_pid
            rprint(
                f"[yellow][*] A newer archivebox process took over the {components} "
                f"(pid={owner_pid}). Work will continue there, and will resume here if that process exits and work still remains.[/yellow]",
                file=sys.stderr,
            )
            announced = True
        time.sleep(interval)
    command.modified_at = timezone.now()
    command.save(update_fields=["modified_at"])
    return {"resumed": announced, "previous_owner_pid": previous_owner_pid}


def standby_until_foreground_runner_needed(
    command,
    *,
    data_dir: str | Path,
    interval: float = 2.0,
    work_is_complete: Callable[[], bool] | None = None,
    ready: Callable[[], bool] | None = None,
) -> dict[str, object]:
    from archivebox.workers.supervisord_util import reap_foreground_supervisord_process

    announced = False
    previous_owner_pid = None
    while True:
        if work_is_complete is not None and work_is_complete():
            return {"resumed": announced, "previous_owner_pid": previous_owner_pid, "work_completed": True}
        if command_owns_foreground_runner(command, data_dir=data_dir) and (ready is None or ready()):
            break
        reap_foreground_supervisord_process()
        if not announced:
            owner = foreground_runner_owner(data_dir=data_dir)
            owner_pid = owner.pid if owner else "unknown"
            previous_owner_pid = owner_pid
            rprint(
                f"[yellow][*] A newer archivebox process took over the orchestrator and plugin services "
                f"(pid={owner_pid}). Work will continue there, and will resume here if that process exits and work still remains.[/yellow]",
                file=sys.stderr,
            )
            announced = True
        time.sleep(interval)
    command.modified_at = timezone.now()
    command.save(update_fields=["modified_at"])
    return {"resumed": announced, "previous_owner_pid": previous_owner_pid, "work_completed": False}
