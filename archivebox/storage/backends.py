import os
from datetime import timedelta
from functools import cache, cached_property
from pathlib import Path
from threading import local
from typing import cast

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import storages

from django_filesystem_migrations.storage import LocalStorage

from archivebox.config.constants import CONSTANTS


def archive_storage():
    # FileField migrations must not serialize a particular collection's local path.
    return cast(ArchiveStorage, storages["archive"])


def valid_name(name):
    return (
        bool(name)
        and "\\" not in name
        and "\x00" not in name
        and all(part.casefold() not in {"", ".", "..", ".persona", ".abx-dl"} for part in name.split("/"))
    )


def link_destination(name, target, *, restoring=False):
    """Validate each hop, even when a later symlink would return to this capture."""
    from archivebox.misc.archive_ownership import snapshot_location

    root, _ = snapshot_location(CONSTANTS.ARCHIVE_DIR / name)
    destination = os.path.normpath(os.path.join(os.path.dirname(name), target))
    # The same owner can have both private and public captures. Sharing a
    # username or an archive mount grants no authority over a sibling key.
    if not valid_name(destination) or (not restoring and not (CONSTANTS.ARCHIVE_DIR / destination).is_relative_to(root)):
        raise SuspiciousFileOperation(name)
    return destination


class UploadPending(OSError):
    pass


def read_remote(name, open_file):
    try:
        return open_file()
    except FileNotFoundError:
        from django.db import connection

        if not connection.get_autocommit():
            raise
        from archivebox.misc.archive_ownership import snapshot_location
        from archivebox.core.models import Snapshot
        from archivebox.misc.db import wait_for_storage_upload
        from archivebox.storage.workers import active_upload
        from django.utils import timezone

        try:
            _, query = snapshot_location(CONSTANTS.ARCHIVE_DIR / name)
        except ValueError as exc:
            raise FileNotFoundError(name) from exc
        snapshot = Snapshot.objects.filter(query, status="sealed").only("pk", "modified_at").first()
        if snapshot is None:
            raise
        key = f"core.snapshot:{snapshot.pk}"
        recent = settings.ARCHIVE_STORAGE_UPLOAD and snapshot.modified_at > timezone.now() - timedelta(seconds=5)
        # Reading on a web server must not wait on a different machine's
        # background scan. The shared object itself determines availability.
        if not recent and not active_upload(key):
            raise
        wait_for_storage_upload(snapshot.pk, lambda: active_upload(key), recent=recent)
        try:
            return open_file()
        except FileNotFoundError:
            # The claim covers the capture, not each file. Other uploads can
            # still hold it after the requested object becomes readable.
            if recent or active_upload(key):
                raise UploadPending(name) from None
            raise


@cache
def local_storage(**options):
    # A FileField keeps the storage it received when Django loaded the model.
    # Reconfiguring just the remote must preserve that same local backend.
    return ArchiveStorage(**options)


_clients = local()


def close_thread_storage():
    # SFTP transports own a reader thread. A short-lived scanner must
    # explicitly close its own session without touching shared SDK pools.
    remote = getattr(_clients, "remote", None)
    if remote is not None:
        vars(_clients).clear()
        if hasattr(remote, "close"):
            remote.close()
        elif remote._connection is not None:
            remote._connection.close()


class ArchiveStorage(LocalStorage):
    """Write locally. Only missing reads fall through to the same remote key."""

    @cached_property
    def location(self):
        return str(CONSTANTS.ARCHIVE_DIR)

    @property
    def remote(self):
        config = settings.STORAGES.get("archive_remote")
        if not config:
            return None
        from .connection import BACKENDS

        if config["BACKEND"] in (BACKENDS["ftp"][1], BACKENDS["sftp"][1]):
            # FTP changes the working directory per operation. SFTP likewise
            # holds one stateful channel. Never share these across transfers.
            if getattr(_clients, "config", None) is not config:
                _clients.remote = storages.create_storage(config)
                _clients.config = config
            return _clients.remote
        return storages["archive_remote"]

    valid_name = staticmethod(valid_name)

    read_remote = staticmethod(read_remote)
    link_suffix = ".rclonelink"
    temp_prefix = ".archivebox-"

    def restore_root(self, path: Path) -> Path:
        from archivebox.misc.archive_ownership import snapshot_location

        root, _ = snapshot_location(path)
        return root

    def permitted_shared_file(self, root, path, current, *, links, authorize):
        from archivebox.core.collection_dedupe import permitted_shared_file

        return permitted_shared_file(root, path, current, storage=self, links=links, authorize=authorize)

    def recorded(self, name):
        """Bound every metadata lookup to one snapshot, even on a cold disk."""
        from archivebox.misc.archive_ownership import snapshot_location
        from archivebox.core.models import Snapshot
        from .models import File

        if "archive_remote" not in settings.STORAGES:
            return None
        if not name:
            return File.objects.all()
        try:
            _, query = snapshot_location(Path(self.path(name)))
        except ValueError:
            return File.objects.none()
        return File.objects.filter(snapshot_id__in=Snapshot.objects.filter(query).values("pk"))


def restore_snapshot(snapshot, prefix=""):
    if "archive_remote" not in settings.STORAGES:
        return
    storage = archive_storage()
    root = snapshot.output_dir.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    name = f"{root}/{prefix}" if prefix else root
    for relative, _ in storage.children(name):
        # The listing already selected recorded paths. Avoid a second SQL
        # lookup per file, and match a local walk when old receipts mention
        # vanished runtime files. Other remote errors must propagate.
        try:
            storage.restore(f"{name}/{relative}", recorded=False)
        except FileNotFoundError:
            continue
