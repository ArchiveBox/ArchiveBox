"""Commit storage cleanup requests with the deletion, never with a network call."""

import logging
import os
from datetime import timedelta
from itertools import batched

from django.conf import settings
from django.core import signing
from django.db import connections
from django.db.models import Q
from django.utils import timezone

from .backends import valid_name
from .models import File

logger = logging.getLogger(__name__)


def destination():
    options = settings.STORAGES["archive_remote"]["OPTIONS"]
    return [str(options.get(key, "")) for key in ("bucket_name", "endpoint_url", "location", "region_name")]


def queue_deletion(sender, instance, using, origin, **kwargs):
    if not settings.ARCHIVE_S3_UPLOAD or "archive_remote" not in settings.STORAGES:
        return
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Machine, Process

    plugin = ""
    capture = instance
    if sender is ArchiveResult:
        # Cascades already have a snapshot job. Use post_delete for a queryset
        # deletion so all hooks in this batch have disappeared before testing.
        if not isinstance(origin, ArchiveResult) and getattr(origin, "model", None) is not ArchiveResult:
            return
        capture = instance.snapshot
        plugin = instance.plugin
        if not valid_name(plugin) or "/" in plugin or capture.archiveresult_set.filter(plugin=plugin).exists():
            return

    roots = capture.storage_path_candidates() if isinstance(capture, Snapshot) else capture.output_dir_candidates
    prefixes = tuple(root.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() + "/" for root in roots)
    if plugin:
        prefixes = tuple(f"{prefix}{plugin}/" for prefix in prefixes)

    machine = Machine.current()
    jobs = Process.objects.using(using)

    def command(worker_type, names):
        # Bind delayed jobs to the original destination. A restored collection
        # with a different bucket must never replay them against the new one.
        payload = [destination(), capture._meta.label_lower, str(capture.pk), plugin, names]
        return [signing.dumps(payload, salt=worker_type, compress=True)]

    if connections[using].vendor == "postgresql":
        # The deleting machine already removes its own outputs. Queue one job
        # per peer, including offline machines, even for unuploaded snapshots.
        # Only the machine with that local filesystem can finish its job.
        peers = Machine.objects.using(using).exclude(pk=machine.pk).values_list("pk", flat=True)
        paths = (root / plugin for root in roots) if plugin else capture.output_paths_for_delete()
        names = [path.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix() for path in paths]
        cmd = command("storage-delete-local", names)
        jobs.bulk_create(
            [
                Process(machine_id=peer, process_type=Process.TypeChoices.WORKER, worker_type="storage-delete-local", cmd=cmd)
                for peer in peers
            ],
        )

    def enqueue(names):
        jobs.create(
            machine=machine,
            process_type=Process.TypeChoices.WORKER,
            worker_type="storage-delete",
            cmd=command("storage-delete", names),
        )

    if not isinstance(capture, Snapshot):
        # Crawl files have no snapshot FK. Only these UUID directories are
        # owned by this crawl, never a parent domain or another snapshot.
        enqueue(prefixes)
        return
    rows = File.objects.using(using).filter(snapshot=capture)
    entries = [(pk, key) for pk, key in rows.values_list("pk", "path") if key.startswith(prefixes) and valid_name(key)]
    for batch in batched(entries, 500):
        enqueue([key for _, key in batch])
        if plugin:
            rows.filter(pk__in=[pk for pk, _ in batch]).delete()


def pending_deletions(storage=None):
    from archivebox.machine.models import Machine, Process

    # Only the storage worker passes a backend. Local filesystem jobs can
    # also run in the existing deletion thread on a peer without S3.
    eligible = Q(worker_type="storage-delete-local", machine=Machine.current())
    if storage is not None and settings.ARCHIVE_S3_UPLOAD and storage.remote is not None:
        eligible |= Q(worker_type="storage-delete")
    return Process.objects.filter(eligible, status="queued", retry_at__lte=timezone.now()).order_by("retry_at")


def drain_deletions(storage=None):
    from django.apps import apps
    from archivebox.config.constants import CONSTANTS
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS
    from .maintenance import remote_files
    from .workers import active_upload

    for job in list(pending_deletions(storage)[:50]):
        if not job.safe_update({"retry_at": timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)}):
            continue
        try:
            target, model, pk, plugin, names = signing.loads(job.cmd[0], salt=job.worker_type)
            local = job.worker_type == "storage-delete-local"
            if (not local and target != destination()) or active_upload(f"{model}:{pk}"):
                continue

            capture = apps.get_model(model)
            paths = {}
            if local:
                # Pin the entries for this attempt only. A rescan can import
                # a directory while this job is waiting for PostgreSQL.
                root = CONSTANTS.ARCHIVE_DIR.resolve()
                for name in names:
                    path = root / name
                    if not valid_name(name) or path.parent.resolve() != path.parent:
                        raise ValueError("Unsafe archive deletion path")
                    try:
                        paths[path] = path.lstat()
                    except FileNotFoundError:
                        continue

            # Recheck after filesystem lookups, immediately before removal.
            live = capture.objects.filter(pk=pk).first()
            if plugin:
                if live is None or live.archiveresult_set.filter(plugin=plugin).exists():
                    job.mark_exited(exit_code=0)
                    continue
            elif live is not None:
                job.mark_exited(exit_code=0)
                continue
            if local:
                for path, original in paths.items():
                    try:
                        current = path.lstat()
                    except FileNotFoundError:
                        continue
                    if not os.path.samestat(original, current):
                        raise OSError(f"Output changed during deletion: {path}")
                    capture.delete_output_paths((path,))
            elif storage is not None:
                if model == "crawls.crawl":
                    names = [key for prefix in names for key, _ in remote_files(storage.remote, prefix)]
                for name in names:
                    storage.remote.delete(name)
            job.mark_exited(exit_code=0)
        except Exception:
            logger.exception("Storage deletion %s remains queued", job.pk)
