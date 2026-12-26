"""Commit storage cleanup requests with the deletion, never with a network call."""

import hashlib
import json
import logging
import os
import stat
from contextlib import contextmanager
from datetime import timedelta
from itertools import batched

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Now
from django.utils import timezone

from .backends import valid_name
from archivebox.misc.db import require_writable, sqlite_immediate_transaction_mode

from .models import File

logger = logging.getLogger(__name__)


def destination():
    # Job signatures are readable. Never serialize a connection URL or
    # credentials into the queue, even for providers without a bucket name.
    config = settings.STORAGES["archive_remote"]
    options = config.get("OPTIONS", {})
    target = {
        k: v
        for k, v in options.items()
        if k not in {"access_key", "secret_key", "account_key", "client_config", "credentials", "app_secret"}
    }
    if "params" in target:
        target["params"] = {k: v for k, v in target["params"].items() if k != "password"}
    return hashlib.sha256(json.dumps([config["BACKEND"], target], sort_keys=True, default=str).encode()).hexdigest()


def register_storage_worker():
    from archivebox.machine.models import Machine

    # A Machine row can come from an imported archive or a one-off CLI.
    # Only servers that actually ran storage for this destination participate.
    # Last-seen timestamps would silently drop an offline server's cleanup.
    machine = Machine.current()
    target = destination()
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        row = Machine.objects.select_for_update().get(pk=machine.pk)
        if row.config.get("_ARCHIVE_STORAGE_WORKER") != target:
            Machine.objects.filter(pk=row.pk).update(config={**row.config, "_ARCHIVE_STORAGE_WORKER": target})


def cleanup_command(worker_type, capture, plugin, names, *, target=None):
    # Bind delayed jobs to their original destination, even after a restore.
    payload = [target or destination(), capture._meta.label_lower, str(capture.pk), plugin, names]
    return [signing.dumps(payload, salt=worker_type, compress=True)]


def queue_persona_deletion(sender, instance, using, **kwargs):
    from archivebox.machine.models import Machine, Process

    # Django clears instance.pk before an outer admin transaction commits.
    # Capture identity only. Resolving persona.path would already read disk.
    pk, name = instance.pk.hex, instance.name
    local = Machine.current_readonly(fields=("pk",))
    workers = Machine.objects.using(using).filter(config__has_key="_ARCHIVE_STORAGE_WORKER")
    peers = dict(workers.values_list("pk", "config___ARCHIVE_STORAGE_WORKER"))
    targets = set(peers.values())
    if "archive_remote" in settings.STORAGES:
        targets.add(destination())

    remote = [cleanup_command("storage-delete", instance, "", [], target=target) for target in targets if target]

    def enqueue(machine):
        jobs = [Process(machine=machine, process_type=Process.TypeChoices.WORKER, worker_type="storage-delete", cmd=cmd) for cmd in remote]
        # A peer may have been offline since its last profile download. Its
        # local cleanup is independent of the currently configured bucket.
        for peer in set(peers) | {machine.pk}:
            kind = "persona-delete-local"
            cmd = signing.dumps([str(peer), pk, name], salt=kind)
            # The on-commit drain compares against database Now(). Python's
            # extra microseconds can put a new job ahead of SQLite's clock.
            jobs.append(Process(machine_id=peer, process_type=Process.TypeChoices.WORKER, worker_type=kind, cmd=[cmd], retry_at=Now()))
        Process.objects.using(using).bulk_create(jobs)
        # Local-only installations may have no storage worker. Try this
        # machine after commit and leave failed removals for the runner.
        transaction.on_commit(drain_persona_deletions, using=using, robust=True)

    if local is None:
        # Only the first-ever registration probes the host and writes config.
        transaction.on_commit(lambda: enqueue(Machine.current()), using=using)
    else:
        enqueue(local)


def pending_persona_deletions(*, due=True):
    from archivebox.machine.models import Machine, Process

    pending = Process.objects.filter(worker_type="persona-delete-local", status="queued")
    if due:
        return pending.filter(machine=Machine.current(), retry_at__lte=Now())
    return pending.filter(machine=Machine.current_readonly(fields=("pk",)))


def deleting_persona_names():
    # Block reuse of stale cookies while a returning peer still has work
    # queued, including jobs currently claimed or waiting for retry.
    return {
        signing.loads(cmd[0], salt="persona-delete-local")[2].casefold()
        for cmd in pending_persona_deletions(due=False).values_list("cmd", flat=True)
    }


def drain_persona_deletions():
    from .personas import delete_local_persona

    for job in pending_persona_deletions().order_by("retry_at")[:50]:
        try:
            peer, pk, name = signing.loads(job.cmd[0], salt=job.worker_type)
            if peer != str(job.machine_id):
                raise ValueError("Persona deletion belongs to another machine")
            with deletion_claim(job) as lost:
                if lost is not None:
                    delete_local_persona(pk, name, lost)
        except Exception:
            logger.exception("Local persona deletion %s remains queued", job.pk)


def queue_peer_cleanup(capture, *, plugin="", replaced=None, using="default"):
    from archivebox.config.constants import CONSTANTS
    from archivebox.machine.models import Machine, Process

    # Offline workers drain their own queue when they return. The writer
    # already owns the new bytes or has handled its own local deletion.
    local = Machine.current_readonly(fields=("pk",))
    peers = list(
        Machine.objects.using(using)
        .filter(config___ARCHIVE_STORAGE_WORKER=destination())
        .exclude(pk=local.pk if local else None)
        .values_list("pk", flat=True),
    )
    if not peers:
        return
    if replaced is None:
        paths = (root / plugin for root in capture.storage_path_candidates()) if plugin else capture.output_dir_candidates
        names = [path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() for path in paths]
        kind = "storage-delete-local"
    else:
        names = replaced
        kind = "storage-refresh"
    cmd = cleanup_command(kind, capture, plugin, names)
    Process.objects.using(using).bulk_create(
        [Process(machine_id=peer, process_type=Process.TypeChoices.WORKER, worker_type=kind, cmd=cmd) for peer in peers],
    )


def delete_snapshot_files(snapshot, using):
    """Drain a durable snapshot deletion before Django collects its children."""
    from archivebox.machine.models import Machine

    if "archive_remote" in settings.STORAGES:
        # The snapshot is already marked for deletion. Publish all keys
        # before dropping their only catalog record, even on a fresh CLI.
        queue_remote_deletion(snapshot, using, machine=Machine.current())

    # Global Django delete receivers cause the collector to instantiate and
    # signal every File in a single transaction. Limit each collector instead.
    rows = File.all_objects.using(using).filter(snapshot=snapshot)
    from collections import Counter

    removed = Counter()
    while ids := list(rows.values_list("pk", flat=True)[:500]):
        with sqlite_immediate_transaction_mode(using):
            _, counts = rows.filter(pk__in=ids).delete()
        removed.update(counts)
    return removed


def plugin_in_use(snapshot, plugin, using):
    # A later result can reference an earlier plugin's files by root-relative
    # path. A directory cleanup would remove those surviving outputs too.
    from archivebox.config.constants import CONSTANTS

    if snapshot.archiveresult_set.using(using).filter(plugin=plugin).exists():
        return True
    from .inventory import manifest_files

    legacy = snapshot.archiveresult_set.using(using).exclude(legacy_output_files={}).values_list("pk", "plugin", "legacy_output_files")
    if any(name.startswith(plugin + "/") for name in manifest_files(legacy)):
        return True
    root = snapshot.get_storage_path_for_version(snapshot._fs_current_version())
    prefix = (root / plugin).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/"
    return File.all_objects.using(using).filter(snapshot=snapshot, path__startswith=prefix, result_links__isnull=False).exists()


def queue_deletion(sender, instance, using, origin, **kwargs):
    if "archive_remote" not in settings.STORAGES:
        return
    from archivebox.core.models import ArchiveResult, Snapshot

    plugin = ""
    capture = instance
    if sender is ArchiveResult:
        # Cascades already have a snapshot job. Use post_delete for a queryset
        # deletion so all hooks in this batch have disappeared before testing.
        if not isinstance(origin, ArchiveResult) and getattr(origin, "model", None) is not ArchiveResult:
            return
        capture = instance.snapshot
        plugin = instance.plugin
        if not valid_name(plugin) or "/" in plugin or plugin_in_use(capture, plugin, using):
            return

    queue_peer_cleanup(capture, plugin=plugin, using=using)
    if sender is Snapshot and getattr(instance, "_output_files_deleted", False):
        return  # Direct deletion already queued the manifest and catalog.
    queue_remote_deletion(capture, using, result=instance if plugin else None)


def queue_remote_deletion(capture, using, *, result=None, machine=None):
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Machine, Process

    plugin = result.plugin if result else ""
    roots = capture.storage_path_candidates() if isinstance(capture, Snapshot) else capture.output_dir_candidates
    prefixes = tuple(root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/" for root in roots)
    if plugin:
        prefixes = tuple(f"{prefix}{plugin}/" for prefix in prefixes)

    # Machine.current() can probe hardware and reconcile ArchiveBox.conf.
    # Delete signals run inside the collector transaction, so use SQL only.
    machine = machine or Machine.current_readonly(fields=("pk",))
    jobs = Process.objects.using(using)

    def enqueue(batches):
        commands = [cleanup_command("storage-delete", capture, plugin, names) for names in batches]
        if not commands:
            return

        def save_jobs():
            owner = machine or Machine.current()
            jobs.bulk_create(
                [
                    Process(machine=owner, process_type=Process.TypeChoices.WORKER, worker_type="storage-delete", cmd=cmd)
                    for cmd in commands
                ],
            )

        if machine:
            save_jobs()
        else:
            # An unregistered CLI host has no Process.machine FK yet. Only
            # this first registration needs to wait for the collector to exit.
            transaction.on_commit(save_jobs, using=using)

    if not isinstance(capture, Snapshot):
        # Crawl files have no snapshot FK. Only these UUID directories are
        # owned by this crawl, never a parent domain or another snapshot.
        enqueue([prefixes])
        return
    from .inventory import manifest_files

    # A post-delete signal still has the old manifest on the deleted instance.
    # Do not lose keys when a snapshot is removed before its backfill.
    legacy = (
        [(result.pk, plugin, result.legacy_output_files)]
        if result is not None
        else capture.archiveresult_set.using(using).exclude(legacy_output_files={}).values_list("pk", "plugin", "legacy_output_files")
    )
    # Even unverified reports have File rows. Historical prefixes can
    # differ, so include each possible spelling until migration completes.
    rows = File.all_objects.using(using).filter(snapshot=capture)
    entries = {}
    for pk, key, registered in rows.values_list("pk", "path", "is_registered"):
        if not key.startswith(prefixes) or not valid_name(key):
            continue
        entries[key] = pk
        if registered:
            continue
        suffix = next(key[len(prefix) :] for prefix in prefixes if key.startswith(prefix))
        for prefix in prefixes:
            entries.setdefault(prefix + suffix, None)
    for name in manifest_files(legacy):
        if not plugin or name.startswith(plugin + "/"):
            for root in roots:
                key = (root / name).relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
                if valid_name(key):
                    entries.setdefault(key, None)
    enqueue(batched(entries, 500))
    if plugin:
        for batch in batched((pk for pk in entries.values() if pk is not None), 500):
            rows.filter(pk__in=batch).delete()


@contextmanager
def deletion_claim(job):
    from archivebox.crawls.locks import renew_process_claim
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # One job may contain hundreds of remote keys. The next worker must not
    # claim a slow batch just because the first minute elapsed. A crashed
    # owner's heartbeat stops and leaves its queue entry available for retry.
    started = timezone.now()
    lease = Now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
    # Compare the previous claim token, written by Django. SQLite's Now()
    # stores milliseconds, so comparing modified_at against a Python datetime
    # with six fractional digits can strand failed jobs after lease expiry.
    pending = Process.objects.filter(pk=job.pk, status="queued", started_at=job.started_at, retry_at__lte=Now())
    if not pending.update(started_at=started, modified_at=Now(), retry_at=lease):
        yield None
        return
    owner = Process.objects.filter(pk=job.pk, status="queued", started_at=started)
    with renew_process_claim(owner, name="storage-delete-heartbeat") as lost:
        yield lost
        if not lost.is_set():
            owner.filter(retry_at__gt=Now()).update(status="exited", exit_code=0, ended_at=Now(), retry_at=None, modified_at=Now())


def drain_deletions(storage):
    drain_persona_deletions()
    if storage.remote is None:
        return
    from archivebox.machine.models import Machine, Process
    from .workers import active_upload
    from archivebox.core.models import Snapshot

    # Filter before limiting so an offline peer cannot stall other workers.
    eligible = Q(worker_type="storage-delete") | Q(worker_type__in=["storage-delete-local", "storage-refresh"], machine=Machine.current())
    pending = Process.objects.filter(eligible, status="queued", retry_at__lte=Now()).order_by("retry_at")
    for job in list(pending[:50]):
        try:
            target, model, pk, plugin, names = signing.loads(job.cmd[0], salt=job.worker_type)
            if target != destination():
                job.safe_update({"retry_at": Now() + timedelta(seconds=10)}, refresh=False)
                continue
            # A direct deletion can still be committing catalog pages.
            # Keep the job queued until the parent row has gone.
            deleting = model == "core.snapshot" and Snapshot.objects.filter(pk=pk, status=Snapshot.DELETING_STATE).exists()
            if deleting or active_upload(f"{model}:{pk}"):
                # Move busy captures behind other due jobs. The next poll can
                # pick them up immediately after the upload releases its claim.
                job.safe_update({"retry_at": Now()}, refresh=False)
                continue
            with deletion_claim(job) as lost:
                if lost is not None:
                    delete_outputs(model, pk, plugin, names, job, lost, storage)
        except Exception:
            logger.exception("Storage deletion %s remains queued", job.pk)


def delete_outputs(model, pk, plugin, names, job, lost, storage):
    from django.apps import apps
    from archivebox.config.constants import CONSTANTS
    from .maintenance import remote_files

    capture = apps.get_model(model)
    paths = {}
    local = job.worker_type != "storage-delete"
    refresh = job.worker_type == "storage-refresh"
    if local:
        # Pin the entries for this attempt only. A rescan can import
        # a directory while this job is waiting for the database.
        root = CONSTANTS.ARCHIVE_DIR.resolve()
        for name in names:
            path = root / name
            if not valid_name(name) or path.parent.resolve() != path.parent:
                raise ValueError("Unsafe archive deletion path")
            try:
                info = path.lstat()
                # A delayed refresh may only drop older, individual files.
                # Never remove a directory or a later local capture.
                if refresh and (not stat.S_ISREG(info.st_mode) or info.st_mtime >= job.created_at.timestamp()):
                    continue
                paths[path] = info
            except FileNotFoundError:
                continue
    # Recheck after filesystem lookups, immediately before removal.
    if plugin:
        live = capture.objects.filter(pk=pk).first()
        if live is None or plugin_in_use(live, plugin, live._state.db):
            return
    elif not refresh and capture.objects.filter(pk=pk).exists():
        return
    if model == "personas.persona":
        from .personas import delete_remote_persona

        delete_remote_persona(storage.remote, pk, lost)
    elif local:
        for path, original in paths.items():
            try:
                current = path.lstat()
            except FileNotFoundError:
                continue
            if not os.path.samestat(original, current):
                raise OSError(f"Output changed during deletion: {path}")
            if lost.is_set():
                return
            require_writable()
            capture.delete_output_paths((path,))
    else:
        if model == "crawls.crawl":
            names = [key for prefix in names for key, _ in remote_files(storage.remote, prefix)]
        for name in names:
            if lost.is_set():
                return
            storage.remote.delete(name)
