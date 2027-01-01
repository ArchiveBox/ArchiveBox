"""Launch the fixed archive operations accepted by the admin."""

import sys
from datetime import datetime
from functools import cache, partial
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Q, Value
from django.utils import timezone

from archivebox.config import CONSTANTS
from archivebox.machine.models import PROCESS_PID_NAMESPACE_KEY, Process
from django_machine_process.models import get_current_pid_namespace
from django_abx_model_workers.progress import JobQueue
from django_abx_model_workers.jobs import run_next_job


TRANSFER_WORKER_TYPE = "crawl-owner-transfer"
TRANSFER_COMMAND = ("crawl", "transfer-owner")
DELETE_WORKER_TYPE = "archive-user-delete"
DELETE_COMMAND = ("manage", "delete_archive_user")
RESCAN_WORKER_TYPE = "snapshot-rescan"
RESCAN_COMMAND = ("manage", "rescan_snapshots")
MIGRATE_WORKER_TYPE = "snapshot-migration"
UPLOAD_WORKER_TYPE = "storage-upload"
CATALOG_WORKER_TYPE = "storage-catalog"


def transfer_args(items):
    raw_crawl, raw_before, raw_after, *options = items
    before, after = int(raw_before), int(raw_after)
    if min(before, after) < 1 or before == after:
        raise ValueError
    args = [str(UUID(raw_crawl)), str(before), str(after)]
    if options:
        (option,) = options
        if not option.startswith("--snapshot-id="):
            raise ValueError
        args.append(f"--snapshot-id={UUID(option.split('=', 1)[1]).hex}")
    return args


def delete_args(items):
    target, actor, *options = items
    if actor.startswith("--deleted-at="):
        when = datetime.fromisoformat(actor.removeprefix("--deleted-at="))
        if not timezone.is_aware(when):
            raise ValueError
        actor = f"--deleted-at={when.isoformat()}"
    elif int(actor) < 1:
        raise ValueError
    if int(target) < 1 or options not in ([], ["--resume"]):
        raise ValueError
    return [str(int(target)), actor, *options]


def snapshot_ids(items):
    from archivebox.core.rescan import SCAN_BUDGET

    if not 0 < len(items) <= SCAN_BUDGET:
        raise ValueError
    return [UUID(pk).hex for pk in items]


def snapshot_paths(items):
    from archivebox.core.rescan import rescan_paths

    return [path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() for path in rescan_paths(items)]


@cache
def filesystem_background_jobs():
    """Register the scanner, worker and progress display together.

    Only installed code selects executable commands and validators. A plugin
    contributes a membership check and a hook through get_update_jobs. Its
    queued payload is restricted to the same bounded snapshot IDs on both
    sides of the subprocess boundary.
    """
    from archivebox.core.models import Snapshot
    from archivebox.core.rescan import reconcile_plugin, reconcile_rescan, rescan_paths, scan_page
    from archivebox.core.management.commands.delete_archive_user import delete_archive_user
    from archivebox.crawls.owner_transfer import transfer_inactive_crawl_owner
    from archivebox.plugins.updates import get_update_jobs
    from archivebox.storage.cleanup import delete_outputs
    from archivebox.storage.personas import delete_local_persona
    from archivebox.storage.maintenance import missing_indexes, rescan_snapshot
    from archivebox.storage.workers import sealed_captures, upload_capture

    paths = dict(command=RESCAN_COMMAND, scan=scan_page, validate=snapshot_paths, run=reconcile_rescan, parse=rescan_paths)
    jobs = {
        UPLOAD_WORKER_TYPE: dict(
            label="Uploading captures",
            unit="captures",
            scan=sealed_captures,
            run=upload_capture,
            leased=True,
        ),
        CATALOG_WORKER_TYPE: dict(
            label="Registering files",
            unit="snapshots",
            scan=missing_indexes,
            run=rescan_snapshot,
            leased=True,
            recheck=missing_indexes,
        ),
        Snapshot.DELETING_STATE: dict(
            label="Deleting snapshots",
            unit="snapshots",
            sampled=True,
            scan=Snapshot.pending_deletions,
            run=Snapshot.delete_requested,
        ),
        DELETE_WORKER_TYPE: dict(
            label="Deleting user accounts",
            unit="records",
            queued_unit="users",
            command=DELETE_COMMAND,
            shared=True,
            validate=delete_args,
            run=delete_archive_user,
            priority=0,
        ),
        TRANSFER_WORKER_TYPE: dict(
            label="Transferring ownership",
            unit="snapshots",
            queued_unit="crawls",
            command=TRANSFER_COMMAND,
            shared=True,
            validate=transfer_args,
            run=transfer_inactive_crawl_owner,
        ),
        MIGRATE_WORKER_TYPE: dict(
            label="Upgrading storage",
            unit="snapshots",
            sampled=True,
            detail=f"→ v{Snapshot.filesystem.current}",
            **paths,
        ),
        RESCAN_WORKER_TYPE: dict(label="Reading changes from disk", unit="snapshots", **paths),
        # These signed requests are part of the parent operation. A peer
        # cleaning its own cache must never produce a second progress bar.
        "storage-delete": dict(signed=True, run=delete_outputs, shared=True),
        "storage-refresh": dict(signed=True, run=delete_outputs),
        "storage-delete-local": dict(signed=True, run=delete_outputs),
        "persona-delete-local": dict(signed=True, run=delete_local_persona),
    }
    for flag, plugins in get_update_jobs().items():
        for plugin, job in plugins.items():
            if callable(job.get("scan")):
                name = job.get("worker_type", plugin)
                if name in jobs or len(name) > 32:
                    raise ValueError(f"Invalid scanner worker type: {name}")
                task = (plugin, flag)
                jobs[name] = dict(
                    label=job.get("label", job["help"]),
                    unit="snapshots",
                    command=RESCAN_COMMAND,
                    task=task,
                    worker_type=name,
                    scan=job["scan"],
                    validate=snapshot_ids,
                    parse=snapshot_ids,
                    run=partial(reconcile_plugin, task),
                    plugin=job,
                )
    return jobs


def _job_size(job, command, queued):
    args = command[2:] if queued else command[5:-2]
    return sum(not arg.startswith("--") for arg in args) if job["command"] == RESCAN_COMMAND else 1


job_queue = JobQueue(
    registry=filesystem_background_jobs,
    process=Process,
    queued_status=Process.StatusChoices.QUEUED,
    running_status=Process.StatusChoices.RUNNING,
    query=Process.objects.filesystem_background_jobs,
    count=_job_size,
    resuming=Q(cmd__4="--resume"),
    cache="progress",
    prefix="filesystem-background-job",
)


def enqueue_crawl_owner_transfer(crawl, owner_id: int, *, snapshot_id=None) -> Process:
    """Queue both a complete crawl and an individual snapshot through the same worker."""
    if crawl.created_by_id == owner_id:
        raise ValidationError("Select a different owner for a completed Crawl.")
    cmd = [str(crawl.pk), str(crawl.created_by_id), str(owner_id)]
    if snapshot_id:
        cmd.append(f"--snapshot-id={snapshot_id}")
    return enqueue_filesystem_background_job(TRANSFER_WORKER_TYPE, cmd)


def queue_owner_changes(rows, field, value):
    # Resolve bulk_update's CASE expressions against the same rows as the
    # write. Keep the physical owner unchanged until the worker publishes.
    from django.db import transaction

    requested = getattr(value, "pk", value)
    if requested is None:
        return 0
    snapshots = field == "owner"
    records = rows.select_related(None).select_for_update()
    if snapshots:
        records = records.select_related("crawl").only("owner_id", "crawl__created_by_id")
    else:
        records = records.only("created_by_id")
    records = records.annotate(new_owner=requested if hasattr(requested, "resolve_expression") else Value(requested))
    count = 0
    for record in records.iterator(chunk_size=200):
        count += 1
        crawl = record.crawl if snapshots else record
        if not record.new_owner or record.new_owner == crawl.created_by_id or (snapshots and record.owner_id == record.new_owner):
            continue
        snapshot_id = record.pk if snapshots else None
        if Process.current_readonly():
            enqueue_crawl_owner_transfer(crawl, record.new_owner, snapshot_id=snapshot_id)
        else:
            # A standalone ORM caller may have no registered process yet.
            # Machine discovery and registration must happen outside the write.
            def enqueue(crawl=crawl, recipient=record.new_owner, snapshot_id=snapshot_id):
                Process.current()
                enqueue_crawl_owner_transfer(crawl, recipient, snapshot_id=snapshot_id)

            transaction.on_commit(enqueue, using=rows.db)
    return count


def enqueue_archive_user_delete(user_id: int, requested_by: int | None = None, *, deleted_at: datetime | None = None) -> Process:
    if (requested_by is None) == (deleted_at is None):
        raise ValidationError("Invalid account deletion request.")
    source = f"--deleted-at={deleted_at.isoformat()}" if deleted_at else str(requested_by)
    return enqueue_filesystem_background_job(DELETE_WORKER_TYPE, [str(user_id), source])


def pending_account_deletion(user_id, using):
    # The snapshot runner can be a different process from the one that
    # paused this account. Bind its cleanup jobs to the same request so
    # finalization never waits for unrelated users or offline cache copies.
    return (
        Process.objects.filesystem_background_jobs([DELETE_WORKER_TYPE], statuses=("queued", "running"), all_machines=True)
        .using(using)
        .filter(Q(cmd__2=str(user_id)) | Q(cmd__5=str(user_id)))
        .order_by("created_at", "pk")
        .values_list("pk", flat=True)
        .first()
    )


def rescan_command() -> list[str]:
    # Bind discovery and the delayed worker to the same storage destination.
    # Never interpret a job from a removed backend as a local cache repair.
    from django.conf import settings
    from archivebox.storage.cleanup import destination

    command: list[str] = list(RESCAN_COMMAND)
    if "archive_remote" in settings.STORAGES:
        command.append(f"--storage={destination()}")
    return command


def enqueue_filesystem_background_job(worker_type: str, items: list[str]) -> Process:
    """Scanners supply work, never an executable or a storage destination."""
    job = Process.filesystem_background_job(worker_type, items)
    job.save(force_insert=True)
    return job


def run_next_filesystem_background_job() -> None:
    run_next_job(
        job_queue.pending(),
        running=lambda: Process.objects.filesystem_background_jobs(job_queue.worker_types(), statuses=("running",)),
        registry=filesystem_background_jobs(),
        scan_command=rescan_command,
        prepare=_prepare_filesystem_background_job,
        cwd=CONSTANTS.DATA_DIR,
        invalid_request="Invalid archive maintenance request.",
    )


def _prepare_filesystem_background_job(job, registration, args):
    job.cmd = [sys.executable, "-m", "archivebox", *args, "--process-id", str(job.pk)]
    job.pwd = str(CONSTANTS.LOGS_DIR / job.worker_type / str(job.pk))
    # A deletion can return to the queue while its child jobs finish.
    # Keep its original storage binding, never copy arbitrary environment
    # values from the submitted job into a privileged subprocess.
    job.env = {PROCESS_PID_NAMESPACE_KEY: get_current_pid_namespace()}
    if registration.get("shared"):
        from archivebox.storage.cleanup import destination

        job.env["_ARCHIVE_STORAGE_WORKER"] = destination()
