from __future__ import annotations

from django_abx_model_workers.claims import claim_scope, held_claims, lifecycle_lock, lifecycle_locks_held, renew_process_claim
import logging
import sys
import threading
import time
from datetime import timedelta
from contextlib import ExitStack, contextmanager
from pathlib import Path
from collections.abc import Generator

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import collection_read_only, sqlite_immediate_transaction_mode, uses_crawl_claims


def crawl_lifecycle_lock_path(crawl_id: str) -> Path:
    return CONSTANTS.DEFAULT_TMP_DIR / "crawl-locks" / f"{crawl_id}.lock"


def _crawl_owners():
    from archivebox.machine.models import Process

    return Process.objects.filter(
        status=Process.StatusChoices.RUNNING,
        env__has_key="CRAWL_ID",
    ).exclude(process_type__in=(Process.TypeChoices.HOOK, Process.TypeChoices.BINARY))


def _queued_crawls():
    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Process

    # This is the outstanding run request, independent of whichever local
    # PID currently holds the runner gate. A CLI takeover replaces that PID.
    return Process.objects.filter(
        status=Process.StatusChoices.QUEUED,
        process_type=Process.TypeChoices.ORCHESTRATOR,
        worker_type=RUNNER_ACTIVE_WORKER_TYPE,
        env__has_key="CRAWL_ID",
    )


def _reserved_crawls():
    # A runner which cannot admit any more URLs from its IP must let
    # another node try. Its live claim still protects the entire teardown.
    return _queued_crawls().exclude(parent_id__isnull=True, env__has_key="RATE_LIMITED_UNTIL")


def owned_crawl_ids(*, live_only=False):
    """Exclude whole crawls in SQL before ordering or limiting either queue."""
    from django.db.models import UUIDField
    from django.db.models.fields.json import KT
    from django.db.models.functions import Cast, Now

    from archivebox.machine.models import Machine, Process

    # A reservation pins the next attempt to a machine. Only an executing
    # process or a temporary operation keeps the crawl STARTED.
    queued = _reserved_crawls()
    if live_only:
        queued = queued.filter(parent_id__isnull=False)
    else:
        # Another local PID can resume this machine's reservation.
        queued = queued.exclude(machine_id=Machine.current().pk, parent_id__isnull=True)
    owners = _crawl_owners() | queued
    owners = owners.filter(retry_at__gt=Now(), env__CRAWL_ID__regex=r"^[a-f0-9]{32}$")
    # API deletion settles the cancelled children from inside its own claim.
    if not live_only and lifecycle_locks_held() and (current := Process.current_readonly()):
        held = held_claims()
        owners = owners.exclude(pk=current.pk, env__CRAWL_ID__in=held).exclude(parent_id=current.pk, env__CRAWL_ID__in=held)
    return owners.annotate(crawl_id=Cast(KT("env__CRAWL_ID"), UUIDField())).values("crawl_id")


def recover_expired_crawl_processes():
    """Retire interrupted remote runners using their own expired claim."""
    from django.db import transaction
    from django.db.models import Q
    from django.db.models.functions import Now
    from archivebox.machine.models import Process

    # A dead host cannot reap its own hook rows. Only retire children of the
    # exact expired runner, never inspect or signal a remote PID. The predicate
    # is rechecked after any concurrent heartbeat by SELECT FOR UPDATE.
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        expired = list(
            _crawl_owners()
            .select_for_update()
            .filter(
                process_type=Process.TypeChoices.ORCHESTRATOR,
                retry_at__lte=Now(),
            )
            .values_list("pk", flat=True),
        )
        if expired:
            Process.objects.filter(
                Q(pk__in=expired) | Q(parent_id__in=expired, process_type__in=[Process.TypeChoices.HOOK, Process.TypeChoices.BINARY]),
                status=Process.StatusChoices.RUNNING,
            ).update(status=Process.StatusChoices.EXITED, ended_at=Now(), modified_at=Now(), retry_at=None, exit_code=1)


@contextmanager
def renew_queued_crawls(process) -> Generator[None]:
    """Keep unfinished crawls local across pauses, delayed retries and local takeover."""
    from django.db import OperationalError, connections
    from django.db.models import Q
    from django.db.models.functions import Now
    from archivebox.config.common import get_config, normalize_runtime_config
    from archivebox.plugins.discovery import current_process_attributes, plugin_operation
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS
    from archivebox.progressmonitor.metrics import crawl_usage_ready, live_crawl_usage

    config = normalize_runtime_config(get_config())
    attributes = current_process_attributes()
    stop = threading.Event()

    def renew():
        from django.db.models import UUIDField
        from django.db.models.fields.json import KT
        from django.db.models.functions import Cast
        from archivebox.crawls.affinity import matches_current_machine
        from archivebox.crawls.models import Crawl
        from archivebox.machine.detect import get_host_stats
        from archivebox.machine.models import Machine

        last_sample = None
        # A runner can be busy on a different crawl or waiting on storage.
        # Never renew an abandoned request after a peer could have taken it.
        try:
            while True:
                try:
                    # A monitoring plugin can fail entering or closing the
                    # span. Neither may stop renewals or hide a DB failure.
                    operation = ExitStack()
                    try:
                        operation.enter_context(plugin_operation("renew_queued_crawls", config, attributes=attributes))
                    except Exception:
                        logging.getLogger(__name__).exception("Could not trace runner heartbeat")
                    try:
                        # Include the migration check in the heartbeat trace.
                        # Shutdown must still exit while writes are paused.
                        if collection_read_only():
                            if stop.wait(10):
                                return
                            continue
                        # Offline rescan must see even an idle runner. Use the
                        # database clock across machines, as for active claims.
                        type(process).objects.filter(pk=process.pk, status=process.StatusChoices.RUNNING).update(modified_at=Now())
                        # Without an explicit runner identity a request belongs
                        # only to its live operation and has its own heartbeat.
                        if uses_crawl_claims():
                            # A hard local takeover leaves auxiliary requests linked
                            # to an exited runner. Resume them on this machine too.
                            queued = _queued_crawls().filter(
                                Q(parent_id__isnull=True)
                                | Q(parent__process_type=process.TypeChoices.ORCHESTRATOR, parent__status=process.StatusChoices.EXITED),
                                machine_id=process.machine_id,
                                retry_at__gt=Now(),
                            )
                            # An edited pin or changed IP must not keep renewing a
                            # reservation that excludes every eligible peer.
                            ids = queued.values_list(Cast(KT("env__CRAWL_ID"), UUIDField()), flat=True)
                            pins = Crawl.objects.filter(pk__in=ids).values_list("pk", KT("config__CRAWL_AFFINITY"))
                            excluded = [pk.hex for pk, query in pins if not matches_current_machine(query)]
                            queued.exclude(env__CRAWL_ID__in=excluded).update(
                                parent_id=None,
                                retry_at=Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
                            )
                        # Registration stats can be days old. Refresh on the shared runner's
                        # existing cadence without touching the config sync timestamp.
                        # A peer web server cannot read node-local scratch.
                        # Send active measurements on the existing 10s heartbeat.
                        usage = live_crawl_usage.copy() if uses_crawl_claims() else {}
                        if usage or last_sample is None or time.monotonic() - last_sample >= 60:
                            last_sample = time.monotonic()
                            if stats := get_host_stats(tmp_dir=config.get("TMP_DIR")):
                                if usage:
                                    stats["crawl_usage"] = usage
                                Machine.objects.filter(pk=process.machine_id).update(stats=stats)
                    finally:
                        try:
                            # Record the real error, but never let telemetry
                            # suppress the runner's connection recovery.
                            operation.__exit__(*sys.exc_info())
                        except Exception:
                            logging.getLogger(__name__).exception("Could not finish runner heartbeat trace")
                except OperationalError:
                    # A database restart invalidates this thread's connection.
                    # Future claims still need heartbeats after it reconnects.
                    connections.close_all()
                    logging.getLogger(__name__).exception("Could not renew queued crawls")
                crawl_usage_ready.wait(10)
                crawl_usage_ready.clear()
                if stop.is_set():
                    return
        finally:
            connections.close_all()

    thread = threading.Thread(target=renew, name="runner-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        crawl_usage_ready.set()
        thread.join()


def defer_crawl_on_machine(crawl_id, until):
    from django.db.models import Q
    from archivebox.machine.models import Machine, Process

    # Only change this machine's reservation. Never overwrite a successor's
    # request or a temporary operation with this runner's local deadline.
    key = str(crawl_id)
    _queued_crawls().filter(
        Q(parent_id__isnull=True) | Q(parent_id=Process.current().pk),
        machine=Machine.current(),
        env__CRAWL_ID=key,
    ).update(
        env={"CRAWL_ID": key, "RATE_LIMITED_UNTIL": int(until * 1000)},
    )


def rate_limited_crawls(keys):
    from django.db.models.functions import Now

    # Serve the runner's last admission decision on every web node, even
    # when the node that answers the poll has no local rate-limit sample.
    rows = _queued_crawls().filter(env__CRAWL_ID__in=keys, env__has_key="RATE_LIMITED_UNTIL", retry_at__gt=Now())
    return {env["CRAWL_ID"]: env["RATE_LIMITED_UNTIL"] for env in rows.values_list("env", flat=True)}


def queue_crawl_on_machine(key, machine_id, *, parent_id=None):
    """Called while inserting the crawl or holding its row for a runner claim."""
    from django.db.models.functions import Now

    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    deadline = Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
    # A new claim supersedes the previous machine's rate limit.
    request = _queued_crawls().filter(env__CRAWL_ID=key)
    # A temporary operation owns its own row. It can coexist with a paused
    # crawl's reservation, which the original runner renews independently.
    if parent_id is not None or not request.update(machine_id=machine_id, retry_at=deadline, parent_id=None, env={"CRAWL_ID": key}):
        Process.objects.create(
            machine_id=machine_id,
            parent_id=parent_id,
            process_type=Process.TypeChoices.ORCHESTRATOR,
            worker_type=RUNNER_ACTIVE_WORKER_TYPE,
            cmd=["run", "--crawl-id", key],
            env={"CRAWL_ID": key},
            retry_at=deadline,
        )


def _claim_crawl(key, process, *, temporary, concurrent=False, affinity=None):
    from django.db import transaction
    from django.db.models.fields.json import KT
    from django.db.models.functions import Now

    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # Serialize just the check and publication. Another node can submit URLs,
    # pause or cancel immediately after commit. Crawl.retry_at is allowed to
    # change during capture, so the independent Process lease owns all siblings.
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        status, current = Crawl.objects.select_for_update(no_key=True).values_list("status", KT("config__CRAWL_AFFINITY")).get(pk=key)
        if affinity is not None and (current or "") != affinity:
            return None
        # Wait for a concurrent renewal to finish before testing its deadline.
        owners = _crawl_owners().filter(env__CRAWL_ID=key)
        if owners.select_for_update().exists() and owners.filter(retry_at__gt=Now()).exists():
            return None
        queued = _queued_crawls().filter(env__CRAWL_ID=key)
        # A peer keeps renewing its reservation during a pause. Waiting for
        # that idle reservation would deadlock the edit that resumes the crawl.
        # Still wait for its active owner and all parent-linked operations.
        paused_edit = status == Crawl.StatusChoices.PAUSED and affinity is None and not concurrent
        # Lock before reading deadlines so a concurrent heartbeat is seen.
        # Sealing cancels a queued run, never another live filesystem operation.
        if queued.select_for_update().exists():
            live = _reserved_crawls().filter(env__CRAWL_ID=key, retry_at__gt=Now())
            if status == Crawl.StatusChoices.SEALED or paused_edit:
                live = live.filter(parent_id__isnull=False)
            elif not temporary or concurrent:
                live = live.exclude(machine_id=process.machine_id, parent_id__isnull=True)
            if live.exists():
                return None
        if temporary:
            # A single server can service several crawls in one PID.
            # Use one existing run request per crawl instead of overwriting
            # the server Process.env. Expired requests get a fresh identity
            # so their former owner cannot renew or release a later claim.
            if paused_edit:
                queued = queued.filter(parent_id__isnull=False)
            queued.delete()
            queue_crawl_on_machine(key, process.machine_id, parent_id=process.pk)
            owner = queued.filter(pk=queued.values_list("pk", flat=True).get())
            # A local CLI takeover retires the parent. Its auxiliary
            # claims must then stop renewing as well.
            return owner.filter(parent__status=Process.StatusChoices.RUNNING) if concurrent else owner
        claimed = bool(
            Process.objects.filter(pk=process.pk, status=Process.StatusChoices.RUNNING)
            .exclude(env__has_key="CRAWL_ID")
            .update(env={**process.env, "CRAWL_ID": key}, retry_at=Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)),
        )
        if (
            claimed
            and uses_crawl_claims()
            and not paused_edit
            and status != Crawl.StatusChoices.SEALED
            and process.process_type == Process.TypeChoices.ORCHESTRATOR
        ):
            # Publish both claims together. Even a hard local process kill
            # leaves the machine time to resume via the replacement runner.
            queue_crawl_on_machine(key, process.machine_id)
        return owners.filter(pk=process.pk) if claimed else None


@contextmanager
def crawl_lifecycle_lock(crawl_id: str, *, blocking: bool = True, concurrent: bool = False, capture: bool = False) -> Generator[bool]:
    from django_compact_uuid import compact_uuid

    # Even an ad hoc CLI without a machine ID can share the database with
    # a named runner. A lock in its private temp directory cannot see that
    # runner. A renewable Process claim serializes admission. Keep the
    # callback scope for nested runners, without pinning a thread or file
    # lock while a cold snapshot is materialized.
    key = str(compact_uuid(crawl_id))
    with claim_scope(key) as nested:
        if nested:
            yield True
            return

        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Process
        from django_supervisord_takeover.shutdown_util import raise_if_shutdown_requested

        process = Process.current()
        # A local takeover retires the previous runner Process immediately.
        # A separate queued row would survive its PID and block the successor.
        # A parallel crawl uses the existing parent-linked Process claim.
        # Its heartbeat and release must never rewrite the primary crawl's ID.
        # _crawl_owners excludes hooks and binaries, including embedded Python
        # callers classified as binaries. A claim on their own row would be
        # invisible to peers even on a machine with an explicit identity.
        temporary = (
            concurrent
            or process.process_type in (Process.TypeChoices.HOOK, Process.TypeChoices.BINARY)
            or (not uses_crawl_claims() and process.process_type != Process.TypeChoices.ORCHESTRATOR)
        )
        previous_env, previous_retry = process.env, process.retry_at
        while True:
            try:
                affinity = None
                if capture:
                    from django.db.models.fields.json import KT
                    from archivebox.crawls.affinity import matches_current_machine

                    # Refresh network data outside the transaction. Compare the expression
                    # under the row lock so a concurrent edit cannot admit the wrong node.
                    affinity = Crawl.objects.values_list(KT("config__CRAWL_AFFINITY"), flat=True).get(pk=key) or ""
                    if not matches_current_machine(affinity):
                        if blocking:
                            raise ValueError(f"This machine does not match CRAWL_AFFINITY for crawl {key}")
                        yield False
                        return
                owner = _claim_crawl(key, process, temporary=temporary, concurrent=concurrent, affinity=affinity)
                if owner is not None:
                    break
            except Crawl.DoesNotExist:
                if blocking:
                    raise
                yield False
                return
            if not blocking:
                yield False
                return
            raise_if_shutdown_requested()
            time.sleep(0.2)

        try:
            with renew_process_claim(
                owner,
                read_only=collection_read_only,
                name="crawl-heartbeat",
                lost_message=f"Lost ownership of crawl {key}",
            ):
                yield True
        finally:
            from django.db import transaction
            from django.db.models.functions import Coalesce, Now

            # Serialize release with a successor's claim. A stale runner can
            # unwind after losing its lease, so check for a replacement too.
            with sqlite_immediate_transaction_mode("default"), transaction.atomic():
                crawl = Crawl.objects.filter(pk=key)
                status = crawl.select_for_update(no_key=True).values_list("status", flat=True).first()
                if concurrent and uses_crawl_claims() and status in Crawl.RUNNABLE_STATES:
                    # Preserve the same machine reservation across daemon restarts.
                    # The claim PK is unique to this attempt, even after takeover.
                    owner.update(parent_id=None)
                elif temporary:
                    owner.delete()
                else:
                    if status is None or status == Crawl.StatusChoices.SEALED:
                        _queued_crawls().filter(env__CRAWL_ID=key).delete()
                    Process.objects.filter(pk=process.pk, env__CRAWL_ID=key).update(env=previous_env, retry_at=previous_retry)
                if status == Crawl.StatusChoices.STARTED:
                    crawl.exclude(pk__in=owned_crawl_ids(live_only=True)).update(
                        status=Crawl.StatusChoices.QUEUED,
                        retry_at=Coalesce("retry_at", Now()),
                        modified_at=Now(),
                    )


@contextmanager
def binary_lifecycle_lock(binary_id: str) -> Generator[None]:
    key = str(binary_id)
    lock_path = CONSTANTS.DEFAULT_TMP_DIR / "binary-locks" / f"{key}.lock"
    with lifecycle_lock(f"binary:{key}", lock_path):
        yield
