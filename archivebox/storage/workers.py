"""Upload one sealed snapshot or crawl under Supervisord."""

import argparse
import hashlib
import sys
from pathlib import Path


def start_upload(supervisor, capture):
    from archivebox.workers.supervisord_util import _shell_join, archivebox_worker_environment, start_worker

    kind = capture._meta.model_name
    name = f"worker_storage_{kind}_{capture.pk}"
    command = [sys.executable, "-m", "archivebox.storage.workers", kind, str(capture.pk)]
    return start_worker(
        supervisor,
        {
            "name": name,
            "command": _shell_join(command),
            "environment": archivebox_worker_environment(command),
            "autostart": "false",
            "autorestart": "false",
            "startsecs": "0",
            "stopasgroup": "true",
            "killasgroup": "true",
            "stdout_logfile": "logs/worker_storage.log",
            "redirect_stderr": "true",
        },
    )


def upload_directory(root, storage):
    from django.core.files import File

    from archivebox.storage.backends import valid_name

    # Only an explicitly submitted, sealed capture is walked. This includes
    # receipts generated after hashes.json and excludes crawl symlink aliases.
    base = Path(storage.location)
    if not root.resolve(strict=True).is_relative_to(base.resolve()):
        raise ValueError(f"Invalid capture directory: {root}")

    def raise_walk_error(error):
        # Path.walk silently skips unreadable directories by default.
        raise error

    remote = storage.remote
    for directory, dirs, files in root.walk(on_error=raise_walk_error):
        dirs[:] = [name for name in dirs if valid_name(name)]
        for filename in files:
            path = directory / filename
            name = path.relative_to(base).as_posix()
            if not valid_name(name) or path.is_symlink() or not path.is_file():
                continue
            # Opening through storage.open here could re-upload a remote file
            # when a local disk disappears. Only a local source is eligible.
            with File(open(storage.path(name), "rb"), name=name) as source:
                if remote.exists(name):
                    # Retrying an interrupted upload must not replace older B2
                    # objects, even when the local file has the same byte count.
                    with remote.open(name, "rb") as saved:
                        if hashlib.file_digest(saved, "sha256").digest() != hashlib.file_digest(source, "sha256").digest():
                            raise FileExistsError(name)
                    continue
                if remote.save(name, source) != name or remote.size(name) != source.size:
                    raise OSError(f"Unable to verify upload: {name}")


def upload(kind, pk):
    from django.core.exceptions import ImproperlyConfigured

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.inventory import register_snapshots
    from archivebox.storage.models import File

    storage = archive_storage()
    if storage.remote is None:
        raise ImproperlyConfigured("Set ARCHIVE_S3_BUCKET_NAME before uploading")
    if kind == "crawl":
        crawl = Crawl.objects.get(pk=pk, status=Crawl.StatusChoices.SEALED)
        snapshots = crawl.snapshot_set.all()
        if snapshots.exclude(status=Snapshot.StatusChoices.SEALED).exists():
            raise ValueError("Crawl contains unsealed snapshots")
        upload_directory(crawl.output_dir, storage)
        captures = snapshots.select_related("crawl__created_by").iterator()
    elif kind == "snapshot":
        captures = [Snapshot.objects.select_related("crawl__created_by").get(pk=pk, status=Snapshot.StatusChoices.SEALED)]
    else:
        raise ValueError(kind)

    for snapshot in captures:
        register_snapshots([snapshot], ArchiveResult, File, snapshot._state.db)
        upload_directory(snapshot.output_dir, storage)


if __name__ == "__main__":
    from archivebox.config.django import setup_django

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("snapshot", "crawl"))
    parser.add_argument("pk")
    args = parser.parse_args()
    setup_django(check_db=True)
    upload(args.kind, args.pk)
