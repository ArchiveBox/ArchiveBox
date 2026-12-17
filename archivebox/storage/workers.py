"""Upload sealed outputs independently of the runner and HTTP processes."""

import argparse
import hashlib
import logging
import os
import stat
import sys
import time
from itertools import batched, chain
from pathlib import Path

logger = logging.getLogger(__name__)


def storage_worker():
    from archivebox.workers.supervisord_util import _shell_join, archivebox_worker_environment

    command = [sys.executable, "-m", "archivebox.storage.workers"]
    return {
        "name": "worker_storage",
        "command": _shell_join(command),
        "environment": archivebox_worker_environment(command, PYTHONUNBUFFERED="1"),
        "autostart": "false",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stdout_logfile": "logs/worker_storage.log",
        "redirect_stderr": "true",
    }


def fingerprint(info):
    # ctime catches same-size edits even when a subprocess restores mtime.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def local_outputs(root, base, *, since=0):
    from archivebox.storage.backends import valid_name

    def raise_walk_error(error):
        raise error

    if not root.resolve(strict=True).is_relative_to(base.resolve()):
        raise ValueError(f"Invalid capture directory: {root}")
    for directory, dirs, files in root.walk(on_error=raise_walk_error):
        dirs[:] = [name for name in dirs if valid_name(name)]
        for filename in files:
            path = directory / filename
            name = path.relative_to(base).as_posix()
            if not valid_name(name) or filename.startswith(".archivebox-"):
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_ctime_ns >= since:
                yield name, info


def compare_remote(remote, name, source):
    if hasattr(remote, "sha256"):
        digest = remote.sha256(name)
    else:
        with remote.open(name, "rb") as saved:
            digest = hashlib.file_digest(saved, "sha256").digest()
    if digest != hashlib.file_digest(source, "sha256").digest():
        raise FileExistsError(name)


def upload_file(storage, name, expected, existing):
    from django.core.files import File

    remote = storage.remote
    path = Path(storage.path(name))
    # A local miss here must never re-upload the remote fallback.
    with path.open("rb") as source:
        if fingerprint(os.fstat(source.fileno())) != expected:
            raise OSError(f"Changed before upload: {name}")
        exists = name in existing if existing is not None else remote.exists(name)
        if exists:
            compare_remote(remote, name, source)
        else:
            try:
                saved = remote.save(name, File(source, name=name))
            except FileExistsError:
                # Conditional writes can fail after the SDK consumed the body.
                source.seek(0)
                compare_remote(remote, name, source)
            else:
                if saved != name:
                    raise OSError(f"Storage changed the archive key: {name}")
    if fingerprint(path.lstat()) != expected:
        raise OSError(f"Changed during upload: {name}")


def upload_capture(capture, storage, since=0):
    from abx_dl.output_files import guess_mimetype
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.storage.inventory import register_files, register_snapshots
    from archivebox.storage.models import File

    root = capture.output_dir
    if not root.is_dir():
        return
    paths = local_outputs(root, Path(storage.location), since=since)
    first = next(paths, None)
    if first is None:
        return
    # A page can take time to drain. Recheck the lease before touching
    # files in case maintenance restarted between the query and this job.
    if not settled(type(capture)).filter(pk=capture.pk).exists():
        return
    new = False
    catalog = File.objects.using(capture._state.db)
    known = {}
    if isinstance(capture, Snapshot):
        registered = register_snapshots([capture], ArchiveResult, File, capture._state.db)
        new = (
            capture.pk not in registered
            and capture.fs_version == Snapshot._fs_current_version()
            and capture.pk.version == 7
            and not root.is_symlink()
        )
        known = {name: (size, mime) for name, size, mime in catalog.filter(snapshot=capture).values_list("path", "size", "mimetype")}
    prefix = root.relative_to(storage.location).as_posix() + "/"
    existing = None
    for batch in batched(chain((first,), paths), 256):
        if isinstance(capture, Snapshot):
            # Subprocesses can publish receipts after hashes.json. Reuse this
            # walk rather than adding a second recursive manifest scan.
            prior = register_files(
                [
                    dict(snapshot_id=capture.pk, archiveresult_id=None, path=name, size=info.st_size, mimetype=guess_mimetype(name))
                    for name, info in batch
                    if name not in known
                ],
                File,
                capture._state.db,
            )
            if not known and capture.pk in prior:
                new = False
        if existing is None and hasattr(storage.remote, "existing_outputs"):
            existing = storage.remote.existing_outputs(prefix, new=new)
        for name, info in batch:
            upload_file(storage, name, fingerprint(info), existing)
            if isinstance(capture, Snapshot) and name in known:
                # Never advertise replacement metadata until publication succeeds.
                mime = guess_mimetype(name)
                if known[name] != (info.st_size, mime):
                    catalog.filter(snapshot=capture, path=name).update(size=info.st_size, mimetype=mime)


def settled(model):
    # Explicit plugin reruns hold a lease on an already sealed snapshot.
    return model.objects.filter(status=model.StatusChoices.SEALED, retry_at__isnull=True).exclude(config__RETRY_PLUGINS__0__isnull=False)


def upload(kind, pk):
    from django.core.exceptions import ImproperlyConfigured
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.storage.backends import archive_storage

    storage = archive_storage()
    if storage.remote is None:
        raise ImproperlyConfigured("Configure remote storage in /admin/storage/setup/ before uploading")
    capture = settled({"crawl": Crawl, "snapshot": Snapshot}[kind]).get(pk=pk)
    if kind == "crawl":
        if capture.snapshot_set.exclude(pk__in=settled(Snapshot).values("pk")).exists():
            raise ValueError("Crawl contains unsettled snapshots")
        snapshots = capture.snapshot_set.select_related("crawl__created_by").order_by("pk")
        remaining = snapshots
        while page := list(remaining[:64]):
            for snapshot in page:
                upload_capture(snapshot, storage)
            remaining = snapshots.filter(pk__gt=page[-1].pk)
    upload_capture(capture, storage)


def sealed_captures(since, retry):
    from django.db.models import Q
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    for model in (Snapshot, Crawl):
        rows = settled(model)
        if since is not None:
            # Failed captures need another turn even without a model change.
            rows = rows.filter(Q(modified_at__gte=since) | Q(pk__in=[pk for cls, pk in retry if cls is model]))
        # Limit each query to one page. An iterator with an open database cursor
        # can hold a SQLite read transaction throughout a slow remote upload.
        if model is Snapshot:
            rows = rows.select_related("crawl__created_by").only(
                "id",
                "url",
                "fs_version",
                "bookmarked_at",
                "timestamp",
                "created_at",
                "crawl__created_by__username",
            )
        else:
            rows = rows.select_related("created_by").only("id", "created_at", "urls", "created_by__username")
        rows = rows.order_by("-pk")
        remaining = rows
        while page := list(remaining[:256]):
            yield from page
            remaining = rows.filter(pk__lt=page[-1].pk)


def reconcile(storage, verified, *, since=None, retry=None):
    from django.utils import timezone

    if retry is None:
        retry = set()
    elif since is None:
        # Full scans rebuild the set and drop deleted or unsealed captures.
        retry.clear()
    started = timezone.now()
    next_poll = time.monotonic() + 2
    for capture in sealed_captures(since, retry):
        # A restart can mean hours of old work. Give new seals priority
        # between captures without letting two uploads race for a key.
        if since is None and time.monotonic() >= next_poll:
            started = reconcile(storage, verified, since=started, retry=retry)
            next_poll = time.monotonic() + 2
        key = (type(capture), capture.pk)
        try:
            before = time.time_ns()
            upload_capture(capture, storage, verified.get(key, 0))
            verified[key] = before
            retry.discard(key)
        except Exception:
            retry.add(key)
            # A single conflict must not strand the next sealed capture.
            # The next reconciliation retries without advancing this key.
            logger.exception("Upload failed for %s %s", type(capture).__name__, capture.pk)
    return started


def run():
    from django.db import close_old_connections
    from django.conf import settings
    from archivebox.storage.backends import archive_storage

    if not settings.ARCHIVE_STORAGE_UPLOAD or "archive_remote" not in settings.STORAGES:
        return
    storage = archive_storage()
    # The sealed rows are the durable queue. Losing these in-memory hints
    # simply rechecks local files against the bucket on restart.
    verified = {}
    retry = set()
    since = None
    next_scan = 0
    while True:
        full = time.monotonic() >= next_scan
        close_old_connections()
        since = reconcile(storage, verified, since=None if full else since, retry=retry)
        if full:
            next_scan = time.monotonic() + 180
        time.sleep(2)


if __name__ == "__main__":
    from archivebox.config.django import setup_django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", nargs="?", choices=("snapshot", "crawl"))
    parser.add_argument("pk", nargs="?")
    args = parser.parse_args()
    setup_django(check_db=True)
    if args.kind and args.pk:
        upload(args.kind, args.pk)
    elif args.kind or args.pk:
        parser.error("Provide both capture type and ID")
    else:
        run()
