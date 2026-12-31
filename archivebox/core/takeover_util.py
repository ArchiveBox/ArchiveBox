"""Coordinate local foreground processes without pretending to provide a distributed lock.

Process rows can only prove PID liveness within the local namespace.
Enforce one active runner per (Machine, DATA_DIR). Independent runners on
other machines coordinate through per-crawl claims in crawls.locks.

These helpers only hand local supervisord/runner ownership between CLI parents.
They must not hold database transactions or filesystem locks while work runs.
"""

from __future__ import annotations


import sys
from pathlib import Path

from django.db.models import Q
from django_supervisord_takeover.takeover_util import RunnerGate, Takeover

from archivebox.config.common import rprint
from archivebox.machine.models import Machine, Process
from archivebox.workers.supervisord_util import active_supervisord_runtime_components, supervisord

RUNNER_ACTIVE_WORKER_TYPE = "worker_runner"
RUNTIME_STACK_STARTING = "start_server_workers"
# Keep the persisted marker recognizable during a rolling upgrade.
FOREGROUND_UPDATE = "extract"

# Supervised runner children cannot elect themselves above their parent.
direct_runner = Q(process_type=Process.TypeChoices.ORCHESTRATOR) & ~Q(parent__process_type=Process.TypeChoices.SUPERVISORD)


def announce_standby(owner, *, runtime: bool):
    components = "orchestrator and plugin services"
    if runtime:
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

    owner_pid = owner.pid if owner else "unknown"
    rprint(
        f"[yellow][*] A newer archivebox process took over the {components} "
        f"(pid={owner_pid}). Work will continue there, and will resume here if that process exits and work still remains.[/yellow]",
        file=sys.stderr,
    )


def runtime_stack(data_dir: Path | None = None) -> Takeover:
    # Only servers own HTTP leadership. A direct run can own the stack
    # when no server is alive, without delaying the next server's bind.
    return Takeover(
        supervisord=supervisord(data_dir),
        priorities=(Q(process_type=Process.TypeChoices.SERVER), direct_runner),
        on_standby=lambda owner: announce_standby(owner, runtime=True),
    )


def foreground_runner(data_dir: Path | None = None) -> Takeover:
    # Unlike HTTP leadership the newest foreground command borrows the runner.
    return Takeover(
        supervisord=supervisord(data_dir),
        priorities=(Q(process_type__in=(Process.TypeChoices.SERVER, Process.TypeChoices.ADD, Process.TypeChoices.UPDATE)) | direct_runner,),
        on_standby=lambda owner: announce_standby(owner, runtime=False),
    )


def runtime_stack_starting() -> bool:
    owner = runtime_stack().owner()
    return bool(owner and owner.worker_type == RUNTIME_STACK_STARTING)


def foreign_machine_exists() -> bool:
    from archivebox.crawls.base_algorithm import live_runner_machines
    from archivebox.misc.db import uses_crawl_claims

    return not uses_crawl_claims() and live_runner_machines().exclude(pk=Machine.current().pk).exists()


def warn_overlap() -> None:
    rprint(
        "[bold yellow]WARNING: Multiple orchestrators sharing a single collection is not officially supported! "
        "Corruption may occur if you run two ArchiveBox workers on the same collection at once.[/bold yellow]",
        file=sys.stderr,
        soft_wrap=True,
    )


def runner_gate(data_dir: Path | None = None) -> RunnerGate:
    return RunnerGate(
        supervisord=supervisord(data_dir),
        process_type=Process.TypeChoices.ORCHESTRATOR,
        active_worker_type=RUNNER_ACTIVE_WORKER_TYPE,
        waiting_worker_type="runner_waiting",
        foreign_machine_exists=foreign_machine_exists,
        on_overlap=warn_overlap,
    )
