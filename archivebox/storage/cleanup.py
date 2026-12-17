"""Queue remote deletes in the deletion transaction and reconcile local copies on each node."""

import logging
import stat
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
    if not settings.ARCHIVE_S3_UPLOAD or storage.remote is None:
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


def local_copies(model):
    from archivebox.config.constants import CONSTANTS

    # Scope ownership to this collection, including when a data directory
    # is pointed at a different shared PostgreSQL database.
    return CONSTANTS.CACHE_DIR / "storage" / CONSTANTS.COLLECTION_ID / model._meta.label_lower


def copy_identity(pk, info):
    # On filesystems exposing birth time, distinguish even a recycled inode.
    return f"{pk.hex}-{info.st_dev}-{info.st_ino}-{getattr(info, 'st_birthtime_ns', 0)}"


def remember_local_copy(root, capture=None):
    """Remember a managed directory, never infer ownership from a UUID alone."""
    if "archive_remote" not in settings.STORAGES:
        return
    from atomicwrites import atomic_write
    from archivebox.config.constants import CONSTANTS
    from archivebox.core.models import Snapshot
    from archivebox.uuid_compat import CompactUUID

    if capture is not None:
        model, pk = type(capture), CompactUUID(str(capture.pk)) if isinstance(capture.pk, str) else capture.pk
    else:
        # restore() has validated the snapshot boundary. Only a legacy
        # timestamp directory needs an extra lookup to recover its UUID.
        model = Snapshot
        if root.parent == CONSTANTS.ARCHIVE_DIR:
            pk = Snapshot.objects.filter(timestamp=root.name).values_list("pk", flat=True).first()
            if pk is None:
                return
        else:
            pk = CompactUUID(root.name)

    try:
        info = root.lstat()
        receipt = local_copies(model) / copy_identity(pk, info)
        if not stat.S_ISDIR(info.st_mode) or receipt.exists():
            return
        relative = root.relative_to(CONSTANTS.ARCHIVE_DIR)
        if root.resolve() != CONSTANTS.ARCHIVE_DIR.resolve() / relative:
            return
        # The cache is disposable. Bind each path to the original directory
        # and ID so a copied or edited receipt can't authorize a different tree.
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with atomic_write(receipt, overwrite=True, encoding="utf-8") as stream:
            stream.write(signing.Signer(salt=str(receipt)).sign(relative.as_posix()))
    except OSError:
        # A cache write failure must not fail capture or replay. The worker
        # will record the directory on the next pass while its row exists.
        logger.exception("Could not record local copy of %s", root)


def remove_local_copy(storage, model, pk, receipt):
    from archivebox.config.constants import CONSTANTS
    from .workers import output_checkpoint

    relative = signing.Signer(salt=str(receipt)).unsign(receipt.read_text())
    if not valid_name(relative):
        raise ValueError(relative)
    root = CONSTANTS.ARCHIVE_DIR / relative
    try:
        info = root.lstat()
    except FileNotFoundError:
        pass
    else:
        # A restore might have replaced the directory or reimported the
        # snapshot since the batch lookup. Preserve either kind of restore.
        if stat.S_ISDIR(info.st_mode) and receipt.name == copy_identity(pk, info):
            if model.objects.filter(pk=pk).exists() or (
                root.parent == CONSTANTS.ARCHIVE_DIR and model.objects.filter(timestamp=root.name).exists()
            ):
                return
            # A slow database lookup gives a concurrent restore time to
            # replace the directory. Recheck the actual entry after that wait.
            if root.resolve() == CONSTANTS.ARCHIVE_DIR.resolve() / relative and receipt.name == copy_identity(pk, root.lstat()):
                model.delete_output_paths((root,))
    checkpoint = output_checkpoint(storage, pk, root)
    checkpoint.unlink(missing_ok=True)
    checkpoint.with_suffix(".rerun").unlink(missing_ok=True)
    receipt.unlink(missing_ok=True)


def reconcile_local_copies(storage):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.uuid_compat import CompactUUID

    # Check all statuses, including active reruns and pending deletes. The
    # deleting machine may be offline or still waiting for a writer to stop.
    # Only committed row removal authorizes cleanup on a different machine.
    for model in (Snapshot, Crawl):
        directory = local_copies(model)
        if not directory.is_dir():
            continue
        for batch in batched(directory.iterdir(), 500):
            entries = {}
            for receipt in batch:
                try:
                    entries[receipt] = CompactUUID(receipt.name.partition("-")[0])
                except ValueError:
                    continue
            present = set(model.objects.filter(pk__in=entries.values()).values_list("pk", flat=True))
            for receipt, pk in entries.items():
                if pk not in present:
                    try:
                        remove_local_copy(storage, model, pk, receipt)
                    except (OSError, ValueError, signing.BadSignature):
                        logger.exception("Failed to remove local copy of %s %s", model._meta.label, pk)
