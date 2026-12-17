"""Commit storage cleanup requests with the deletion, never with a network call."""

import logging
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


def drain_deletions(storage):
    if not settings.ARCHIVE_S3_UPLOAD or storage.remote is None:
        return
    from django.apps import apps
    from archivebox.config.constants import CONSTANTS
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS
    from .maintenance import remote_files
    from .workers import active_upload

    # Filter before limiting so an offline peer cannot stall other workers.
    eligible = Q(worker_type="storage-delete") | Q(worker_type="storage-delete-local", machine=Machine.current())
    pending = Process.objects.filter(eligible, status="queued", retry_at__lte=timezone.now()).order_by("retry_at")
    for job in list(pending[:50]):
        if not job.safe_update({"retry_at": timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)}):
            continue
        try:
            target, model, pk, plugin, names = signing.loads(job.cmd[0], salt=job.worker_type)
            if target != destination() or active_upload(f"{model}:{pk}"):
                continue
            # An import or rerun may have reclaimed this path since deletion.
            live = apps.get_model(model).objects.filter(pk=pk).first()
            if plugin:
                if live is None or live.archiveresult_set.filter(plugin=plugin).exists():
                    job.mark_exited(exit_code=0)
                    continue
            elif live is not None:
                job.mark_exited(exit_code=0)
                continue
            if job.worker_type == "storage-delete-local":
                # The peer can have a different DATA_DIR. Never traverse a
                # redirected parent, but allow unlinking the final symlink.
                root = CONSTANTS.ARCHIVE_DIR.resolve()
                paths = [root / name for name in names]
                if any(not valid_name(name) or path.parent.resolve() != path.parent for name, path in zip(names, paths, strict=True)):
                    raise ValueError("Unsafe archive deletion path")
                apps.get_model(model).delete_output_paths(paths)
                job.mark_exited(exit_code=0)
                continue
            if model == "crawls.crawl":
                names = [key for prefix in names for key, _ in remote_files(storage.remote, prefix)]
            for name in names:
                storage.remote.delete(name)
            job.mark_exited(exit_code=0)
        except Exception:
            logger.exception("Storage deletion %s remains queued", job.pk)
