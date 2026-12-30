"""Launch the fixed archive operations accepted by the admin."""

import json
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta
from functools import cache
from uuid import UUID

from django.core.cache import caches
from django.core.exceptions import ValidationError
from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.utils import timezone

from archivebox.config import CONSTANTS
from archivebox.machine.models import PROCESS_PID_NAMESPACE_KEY, Machine, Process, get_current_pid_namespace
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS


TRANSFER_WORKER_TYPE = "crawl-owner-transfer"
TRANSFER_COMMAND = ("crawl", "transfer-owner")
DELETE_WORKER_TYPE = "archive-user-delete"
DELETE_COMMAND = ("manage", "delete_archive_user")
RESCAN_WORKER_TYPE = "snapshot-rescan"
RESCAN_COMMAND = ("manage", "rescan_snapshots")
MIGRATE_WORKER_TYPE = "snapshot-migration"
UPLOAD_WORKER_TYPE = "storage-upload"


@cache
def archive_jobs():
    """One queue per worker type. The command and payload stay on Process."""
    from archivebox.core.models import Snapshot
    from archivebox.plugins.updates import get_update_jobs

    jobs = {
        # These use the existing dedicated storage workers so a slow transfer
        # never occupies the runner that processes ownership changes.
        UPLOAD_WORKER_TYPE: dict(label="Uploading captures", unit="captures", command=None, leased=True),
        Snapshot.DELETING_STATE: dict(
            label="Deleting snapshots",
            unit="snapshots",
            command=None,
            sampled=True,
            pending=lambda: Snapshot.objects.filter(status=Snapshot.DELETING_STATE).count(),
        ),
        DELETE_WORKER_TYPE: dict(label="Deleting user accounts", unit="records", queued_unit="users", command=DELETE_COMMAND),
        TRANSFER_WORKER_TYPE: dict(label="Transferring ownership", unit="directories", queued_unit="crawls", command=TRANSFER_COMMAND),
        MIGRATE_WORKER_TYPE: dict(
            label="Upgrading storage",
            unit="snapshots",
            command=RESCAN_COMMAND,
            sampled=True,
            detail=f"→ v{Snapshot._fs_current_version()}",
        ),
        RESCAN_WORKER_TYPE: dict(label="Reading changes from disk", unit="snapshots", command=RESCAN_COMMAND),
    }
    for flag, plugins in get_update_jobs().items():
        for plugin, job in plugins.items():
            if callable(job.get("scan")):
                name = job.get("worker_type", plugin)
                if name in jobs or len(name) > 32:
                    raise ValueError(f"Invalid scanner worker type: {name}")
                jobs[name] = dict(label=job.get("label", job["help"]), unit="snapshots", command=RESCAN_COMMAND, task=(plugin, flag))
    return jobs


def worker_types(*, scanned=False):
    return tuple(name for name, job in archive_jobs().items() if job["command"] and (not scanned or job["command"] == RESCAN_COMMAND))


def _archive_processes(*statuses, kinds=None):
    # Keep status as the indexable predicate. With ordinary ANDs SQLite
    # picks the worker_type index and walks years of exited batches on each
    # poll, even with a subquery of live IDs. CASE keeps the filter in SQL.
    parent = Process.current_readonly()
    # HTTP workers may serve the first poll before process registration.
    machine = None if parent else Machine.current_readonly(fields=["id"])
    local = Q(machine_id=parent.machine_id if parent else machine)
    # Shared databases can have independent local indexes and archive roots.
    accepted = Q(process_type=Process.TypeChoices.WORKER, worker_type__in=kinds or worker_types())
    # Only the admin monitor requests upload jobs here. Their counters
    # travel with the batch. queued_uploads still claims local work only.
    accepted &= local | ~Q(worker_type__in=worker_types(scanned=True))
    return Process.objects.filter(Case(When(accepted, then=True), default=False), status__in=statuses).order_by()


def archive_progress(key, counts, *, detail="", queued=False):
    """Report at the point of work, after eligibility checks and lock acquisition."""
    if key is None:
        return
    now = time.time()
    # A scanner can find work long before a worker is able to do it. Keep
    # elapsed time with the actual counts, across pages and lease renewals.
    if not queued:
        counts.setdefault("start", now)
    sample = dict(counts, at=now, detail=detail, queued=queued)
    if isinstance(key, Process):
        # The storage worker owns this batch until the claim ends. Publish
        # just its latest sample on renewal, without a write per capture.
        # Web-only machines cannot read the worker's local progress cache.
        key.stdout = json.dumps(sample)
        return
    with suppress(OSError):
        caches["progress"].set(f"archive-job:{key}", sample, timeout=120)


def advance_archive_progress(key, count, *, queued=False):
    # Workers hand off the same job between passes. Keep these counters
    # disposable so an evicted sample can never interfere with a deletion.
    with suppress(OSError):
        sample = caches["progress"].get(f"archive-job:{key}")
        if sample:
            # The account row itself remains until the final cascade.
            sample["done"] = min(sample["total"] - 1, sample["done"] + count)
            archive_progress(key, sample, detail=sample["detail"], queued=queued)


def clear_archive_progress(key):
    with suppress(OSError):
        caches["progress"].delete(f"archive-job:{key}")


def archive_job_progress(*, live=False):
    """One row per operation. The queue also includes work that has not started."""
    from archivebox.storage.cleanup import destination

    now = time.time()
    target = destination()
    cache = caches["progress"]
    jobs = archive_jobs()
    rows = {}

    def add(kind, sample):
        if not sample or sample["at"] < now - 120 or sample["done"] >= sample["total"]:
            return
        # The admin header is for sustained work. Only a worker knows
        # when it actually began I/O. Queue age, process startup and
        # scanner page size tell us nothing about that.
        if live and (sample.get("queued") or not sample.get("start") or now - sample["start"] < 3):
            return
        if kind not in rows:
            job = jobs[kind]
            rows[kind] = dict(sample, label=job["label"], unit=job["unit"], detail=sample.get("detail") or job.get("detail", ""))
        else:
            row = rows[kind]
            row["total"] += sample["total"]
            row["done"] += sample["done"]
            if not sample.get("queued"):
                row.update(queued=False, detail=sample.get("detail", ""))

    # Read all active jobs through the same status index. The delivery
    # mechanism differs: local workers use the progress cache, workers with
    # a renewable claim include the same sample in their existing heartbeat.
    # Never select arbitrary stdout or a list of capture IDs on a live poll.
    leased = tuple(kind for kind, job in jobs.items() if job.get("leased"))
    pending, running = Process.StatusChoices.QUEUED, Process.StatusChoices.RUNNING
    active = _archive_processes(pending, running, kinds=(*worker_types(), *leased))
    claimed = Q(worker_type__in=leased, cmd__0=target, retry_at__gt=timezone.now())
    active = active.filter(~Q(worker_type__in=leased) | claimed)
    fields = ("pk", "worker_type", "status", "progress", "machine__hostname")
    if live:
        active = active.filter(Q(status=running) | claimed)
    else:
        # One request per user or crawl can mean thousands of pending rows.
        # Only launched, resumed or batched jobs need an individual lookup.
        untouched = Q(status=pending) & ~Q(worker_type__in=(*worker_types(scanned=True), *leased)) & ~Q(cmd__4="--resume")
        for item in active.filter(untouched).values("worker_type").annotate(total=Count("pk")):
            add(item["worker_type"], dict(done=0, total=item["total"], at=now, queued=True))
        active = active.exclude(untouched)
        fields += ("cmd",)
    active = active.annotate(progress=Case(When(claimed, then="stdout")))
    for item in active.values(*fields):
        kind = item["worker_type"]
        if item["progress"] is not None:
            # A valid lease can cover one large file for much longer than
            # the cache TTL. No sample means no I/O has started yet.
            if not item["progress"]:
                continue
            sample = json.loads(item["progress"])
            sample["at"] = now
            sample["detail"] = " · ".join(filter(None, (item["machine__hostname"], sample.get("detail"))))
        else:
            sample = cache.get(f"archive-job:{item['pk']}")
        if not live and not sample:
            queued = item["status"] == pending
            args = item["cmd"][2:] if queued else item["cmd"][5:-2]
            total = sum(not arg.startswith("--") for arg in args) if jobs[kind]["command"] == RESCAN_COMMAND else 1
            sample = dict(done=0, total=total, at=now, queued=queued)
        add(kind, sample)

    # Existing lifecycle queues can report a measured batch without
    # inserting a second Process for every snapshot. Prefer a worker's
    # live batch over a slower aggregate for the same task.
    for kind, job in jobs.items():
        if job.get("sampled") and kind not in rows:
            sample = cache.get(f"archive-job:{kind}")
            # A queued batch can outlive the disposable progress cache.
            # Count the indexed status until a worker reports its own totals.
            if not live and job.get("pending") and (not sample or sample.get("queued")):
                sample = dict(done=0, total=job["pending"](), at=now, queued=True)
            add(kind, sample)
    for kind, row in rows.items():
        if row["queued"] and not row["done"] and not row.get("start"):
            row["unit"] = jobs[kind].get("queued_unit", row["unit"])
    return [rows[kind] for kind in jobs if kind in rows]


def enqueue_crawl_owner_transfer(crawl, owner_id: int, *, snapshot_id=None) -> Process:
    """Queue both a complete crawl and an individual snapshot through the same worker."""
    if crawl.created_by_id == owner_id:
        raise ValidationError("Select a different owner for a completed Crawl.")
    cmd = [str(crawl.pk), str(crawl.created_by_id), str(owner_id)]
    if snapshot_id:
        cmd.append(f"--snapshot-id={snapshot_id}")
    return enqueue_archive_job(TRANSFER_WORKER_TYPE, cmd)


def queue_owner_changes(rows, field, value):
    # Resolve bulk_update's CASE expressions against the same rows as the
    # write. Keep the physical owner unchanged until the worker publishes.
    from django.db import transaction
    from django.db.models import Value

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
    return enqueue_archive_job(DELETE_WORKER_TYPE, [str(user_id), source])


def pending_account_deletion(user_id, using):
    # The snapshot runner can be a different process from the one that
    # paused this account. Bind its cleanup jobs to the same request so
    # finalization never waits for unrelated users or offline cache copies.
    return (
        Process.objects.using(using)
        .filter(worker_type=DELETE_WORKER_TYPE, status__in=["queued", "running"])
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


def enqueue_archive_job(worker_type: str, items: list[str]) -> Process:
    """Scanners supply work, never an executable or a storage destination."""
    from django.db.models.functions import Now
    from archivebox.storage.cleanup import destination

    job = archive_jobs()[worker_type]
    if not items:
        raise ValueError("An archive job needs work")
    # Keep the destination bound to discovery. A delayed worker must never
    # silently switch buckets after configuration changes.
    command = job["command"]
    if job.get("leased"):
        command = [destination()]
    elif command == RESCAN_COMMAND:
        command = rescan_command()
    if not command:
        raise ValueError(f"Invalid archive job: {worker_type}")
    parent = Process.current_readonly()
    if parent is None:
        raise ValidationError("The current ArchiveBox process is not registered.")
    return Process.objects.create(
        machine_id=parent.machine_id,
        parent_id=parent.pk,
        process_type=Process.TypeChoices.WORKER,
        worker_type=worker_type,
        cmd=[*command, *items],
        # The worker can claim this page immediately. SQLite's Now() has
        # millisecond precision. A Python default can look like a future
        # deadline to the very next statement on that same connection.
        retry_at=Now(),
    )


def pending_archive_jobs():
    return (
        _archive_processes(Process.StatusChoices.QUEUED)
        .filter(retry_at__lte=timezone.now())
        .order_by(
            Case(
                When(worker_type=DELETE_WORKER_TYPE, then=Value(0)),
                When(worker_type__in=worker_types(scanned=True), then=Value(2)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            "retry_at",
            "pk",
        )
    )


def run_next_archive_job() -> None:
    runner = Process.current()
    running = set(_archive_processes(Process.StatusChoices.RUNNING).values_list("worker_type", flat=True))
    jobs = pending_archive_jobs()
    # Different operations share the queue, not the lifetime of one
    # subprocess. Their existing crawl locks and publication checks protect
    # individual captures. Don't launch another page of an active operation.
    jobs = jobs.exclude(worker_type__in=running)
    job = jobs.first()
    if job is None:
        return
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
        extra_filter={"status": Process.StatusChoices.QUEUED, "retry_at__lte": timezone.now()},
    ):
        return

    try:
        command = tuple(job.cmd[:2])
        if job.worker_type == TRANSFER_WORKER_TYPE and command == TRANSFER_COMMAND:
            raw_crawl, raw_before, raw_after, *options = job.cmd[2:]
            before, after = int(raw_before), int(raw_after)
            if min(before, after) < 1 or before == after:
                raise ValueError
            args = [*TRANSFER_COMMAND, str(UUID(raw_crawl)), str(before), str(after)]
            if options:
                (option,) = options
                if not option.startswith("--snapshot-id="):
                    raise ValueError
                args.append(f"--snapshot-id={UUID(option.split('=', 1)[1]).hex}")
        elif job.worker_type == DELETE_WORKER_TYPE and command == DELETE_COMMAND:
            target, actor = job.cmd[2:4]
            if actor.startswith("--deleted-at="):
                when = datetime.fromisoformat(actor.removeprefix("--deleted-at="))
                if not timezone.is_aware(when):
                    raise ValueError
                actor = f"--deleted-at={when.isoformat()}"
            elif int(actor) < 1:
                raise ValueError
            if int(target) < 1:
                raise ValueError
            args = [*DELETE_COMMAND, str(int(target)), actor]
            if job.cmd[4:]:
                if job.cmd[4:] != ["--resume"]:
                    raise ValueError
                args.append("--resume")
        elif job.worker_type in worker_types(scanned=True) and command == RESCAN_COMMAND:
            from archivebox.core.rescan import rescan_paths

            prefix = rescan_command()
            if job.cmd[: len(prefix)] != prefix:
                raise ValueError
            items = job.cmd[len(prefix) :]
            if archive_jobs()[job.worker_type].get("task"):
                from archivebox.core.rescan import SCAN_BUDGET

                if not 0 < len(items) <= SCAN_BUDGET:
                    raise ValueError
                args = [*prefix, *(UUID(pk).hex for pk in items)]
            else:
                paths = rescan_paths(items)
                args = [*prefix, *(path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() for path in paths)]
        else:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        job.stderr = "Invalid archive maintenance request."
        job.save(update_fields=["stderr"])
        job.mark_exited(exit_code=1)
        return

    # Build executable arguments from typed IDs, never run stored arbitrary
    # commands or environments. The children own their terminal result.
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
