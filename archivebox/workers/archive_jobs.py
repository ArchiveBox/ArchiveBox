"""Launch the fixed archive operations accepted by the admin."""

import sys
from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from archivebox.config import CONSTANTS
from archivebox.machine.models import PROCESS_PID_NAMESPACE_KEY, Process, get_current_pid_namespace
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS


TRANSFER_WORKER_TYPE = "crawl-owner-transfer"
TRANSFER_COMMAND = ("crawl", "transfer-owner")
DELETE_WORKER_TYPE = "archive-user-delete"
DELETE_COMMAND = ("manage", "delete_archive_user")
WORKER_TYPES = (DELETE_WORKER_TYPE, TRANSFER_WORKER_TYPE)


def enqueue_crawl_owner_transfer(crawl, owner_id: int) -> Process:
    """Record one fixed administrative request without inspecting archive files."""
    if crawl.created_by_id == owner_id or crawl.status != crawl.StatusChoices.SEALED or crawl.retry_at is not None:
        raise ValidationError("Select a different owner for a completed Crawl.")
    return _enqueue_request(
        TRANSFER_WORKER_TYPE,
        [*TRANSFER_COMMAND, str(crawl.pk), str(crawl.created_by_id), str(owner_id)],
    )


def enqueue_archive_user_delete(user_id: int, requested_by: int) -> Process:
    return _enqueue_request(DELETE_WORKER_TYPE, [*DELETE_COMMAND, str(user_id), str(requested_by)])


def _enqueue_request(worker_type: str, cmd: list[str]) -> Process:
    parent = Process.current_readonly()
    if parent is None:
        raise ValidationError("The current ArchiveBox process is not registered.")
    return Process.objects.create(
        machine_id=parent.machine_id,
        parent_id=parent.pk,
        process_type=Process.TypeChoices.WORKER,
        worker_type=worker_type,
        cmd=cmd,
    )


def pending_archive_jobs():
    return Process.objects.filter(
        process_type=Process.TypeChoices.WORKER,
        worker_type__in=WORKER_TYPES,
        status=Process.StatusChoices.QUEUED,
        retry_at__lte=timezone.now(),
    ).order_by(Case(When(worker_type=DELETE_WORKER_TYPE, then=Value(0)), default=Value(1), output_field=IntegerField()), "retry_at", "pk")


def run_next_archive_job() -> None:
    running = set(
        Process.objects.filter(
            worker_type__in=WORKER_TYPES,
            process_type=Process.TypeChoices.WORKER,
            status=Process.StatusChoices.RUNNING,
        ).values_list("worker_type", flat=True),
    )
    jobs = pending_archive_jobs()
    if running:
        # Account deletion can move ahead of an already running transfer;
        # no new transfer starts until the active archive job has finished.
        jobs = jobs.exclude(worker_type=TRANSFER_WORKER_TYPE).exclude(worker_type__in=running)
    job = jobs.first()
    if job is None:
        return
    runner = Process.current()
    # A claimed but not yet launched row remains queued: the reaper must
    # never mistake the scheduler's PID for the transfer subprocess.
    if not job.safe_update(
        {
            "retry_at": timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
            "machine_id": runner.machine_id,
            "parent_id": runner.pk,
            # Until the child records a real outcome, loss of its process must
            # not be interpreted as a successful transfer by the generic reaper.
            "exit_code": 1,
        },
        extra_filter={"status": Process.StatusChoices.QUEUED},
    ):
        return

    try:
        command = tuple(job.cmd[:2])
        if job.worker_type == TRANSFER_WORKER_TYPE and command == TRANSFER_COMMAND:
            raw_crawl, raw_before, raw_after = job.cmd[2:]
            before, after = int(raw_before), int(raw_after)
            if min(before, after) < 1 or before == after:
                raise ValueError
            args = [*TRANSFER_COMMAND, str(UUID(raw_crawl)), str(before), str(after)]
        elif job.worker_type == DELETE_WORKER_TYPE and command == DELETE_COMMAND:
            target, actor = (int(value) for value in job.cmd[2:])
            if min(target, actor) < 1:
                raise ValueError
            args = [*DELETE_COMMAND, str(target), str(actor)]
        else:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        job.stderr = "Invalid archive maintenance request."
        job.save(update_fields=["stderr"])
        job.mark_exited(exit_code=1)
        return

    # Build executable arguments from typed IDs, never run stored arbitrary
    # commands or environments. Both children own their terminal result.
    job.cmd = [sys.executable, "-m", "archivebox", *args, "--process-id", str(job.pk)]
    job.pwd = str(CONSTANTS.LOGS_DIR / job.worker_type / str(job.pk))
    job.env = {PROCESS_PID_NAMESPACE_KEY: get_current_pid_namespace()}
    job.retry_at = None
    try:
        job.launch(background=True, cwd=str(CONSTANTS.DATA_DIR))
    except OSError as error:
        job.stderr = str(error)
        job.save(update_fields=["stderr"])
        job.mark_exited(exit_code=1)
