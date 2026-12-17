"""Commit remote cleanup requests with the deletion, never with a network call."""

import logging
from datetime import timedelta
from itertools import batched

from django.conf import settings
from django.core import signing
from django.utils import timezone

from .backends import valid_name
from .models import File

logger = logging.getLogger(__name__)


def destination():
    options = settings.STORAGES["archive_remote"]["OPTIONS"]
    return [str(options.get(key, "")) for key in ("bucket_name", "endpoint_url", "location", "region_name")]


def queue_deletion(sender, instance, using, origin, **kwargs):
    if not settings.ARCHIVE_S3_DELETE or "archive_remote" not in settings.STORAGES:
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

    def enqueue(names):
        # Bind delayed jobs to the original destination. A restored collection
        # with a different bucket must never replay them against the new one.
        payload = [destination(), capture._meta.label_lower, str(capture.pk), plugin, names]
        Process.objects.using(using).create(
            machine=Machine.current(),
            process_type=Process.TypeChoices.WORKER,
            worker_type="storage-delete",
            cmd=[signing.dumps(payload, salt="storage-delete", compress=True)],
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
    if not settings.ARCHIVE_S3_DELETE or storage.remote is None:
        return
    from django.apps import apps
    from archivebox.machine.models import Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS
    from .maintenance import remote_files
    from .workers import active_upload

    pending = Process.objects.filter(worker_type="storage-delete", status="queued", retry_at__lte=timezone.now()).order_by("retry_at")
    for job in list(pending[:50]):
        if not job.safe_update({"retry_at": timezone.now() + timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)}):
            continue
        try:
            target, model, pk, plugin, names = signing.loads(job.cmd[0], salt="storage-delete")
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
            if model == "crawls.crawl":
                names = [key for prefix in names for key, _ in remote_files(storage.remote, prefix)]
            for name in names:
                storage.remote.delete(name)
            job.mark_exited(exit_code=0)
        except Exception:
            logger.exception("Remote deletion %s remains queued", job.pk)
