import os
import tempfile
from contextlib import contextmanager
from datetime import timedelta
from functools import cache, cached_property
from pathlib import Path
from threading import BoundedSemaphore, local
from typing import cast

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, storages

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
        if not recent and not active_upload(key, local=True):
            raise
        wait_for_storage_upload(snapshot.pk, lambda: active_upload(key, local=True), recent=recent)
        try:
            return open_file()
        except FileNotFoundError:
            # The claim covers the capture, not each file. Other uploads can
            # still hold it after the requested object becomes readable.
            if recent or active_upload(key, local=True):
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


class ArchiveStorage(FileSystemStorage):
    """Write locally. Only missing reads fall through to the same remote key."""

    @cached_property
    def location(self):
        return str(CONSTANTS.ARCHIVE_DIR)

    @property
    def remote(self):
        config = settings.STORAGES.get("archive_remote")
        if not config:
            return None
        if config["BACKEND"] in ("archivebox.storage.connection.ArchiveFTPStorage", "storages.backends.sftpstorage.SFTPStorage"):
            # FTP changes the working directory per operation. SFTP likewise
            # holds one stateful channel. Never share these across transfers.
            if getattr(_clients, "config", None) is not config:
                _clients.remote = storages.create_storage(config)
                _clients.config = config
            return _clients.remote
        return storages["archive_remote"]

    def generate_filename(self, filename) -> str:
        # Django's default strips punctuation and rewrites spaces, which would
        # silently disconnect saved URLs from the existing objects in B2.
        filename = str(filename)
        if not valid_name(filename):
            raise SuspiciousFileOperation(filename)
        return filename

    def get_available_name(self, name, max_length=None) -> str:
        # Storage.save() also accepts names directly, bypassing FileField.
        # Reject overlong keys instead of truncating them onto another object.
        if max_length and len(name) > max_length:
            raise SuspiciousFileOperation(name)
        return self.generate_filename(str(name))

    def path(self, name):
        path = super().path(name)
        if name and (not valid_name(str(name).rstrip("/")) or not Path(path).resolve().is_relative_to(Path(self.location).resolve())):
            raise SuspiciousFileOperation(str(name))
        return path

    def open(self, name, mode="rb"):
        try:
            return super().open(name, mode)
        except FileNotFoundError:
            if mode not in ("r", "rb", "rt"):
                raise
            remote = self.remote
            if remote is None:
                raise
            return read_remote(name, lambda: remote.open(name, mode))

    def recorded(self, name):
        """Bound every metadata lookup to one snapshot, even on a cold disk."""
        from archivebox.misc.archive_ownership import snapshot_location
        from archivebox.core.models import Snapshot
        from .models import File

        if "archive_remote" not in settings.STORAGES:
            return File.objects.none()
        try:
            _, query = snapshot_location(Path(self.path(name)))
        except ValueError:
            return File.objects.none()
        return File.objects.filter(snapshot_id__in=Snapshot.objects.filter(query).values("pk"))

    def exists(self, name):
        return super().exists(name) or self.recorded(name).filter(path=name).exists()

    def size(self, name):
        try:
            return super().size(name)
        except FileNotFoundError:
            size = self.recorded(name).filter(path=name).values_list("size", flat=True).first()
            if size is None:
                raise
            return size

    def children(self, name):
        prefix = str(name).rstrip("/") + "/"
        # A paused generator must never pin a SQLite read cursor while the
        # caller fetches remote bytes. Exhaust one keyset page at a time.
        rows = self.recorded(name).filter(path__startswith=prefix).order_by("pk").values_list("pk", "path", "size")
        remaining = rows
        while page := list(remaining[:500]):
            for _, key, size in page:
                # SQLite LIKE folds case. Object keys do not.
                if key.startswith(prefix):
                    yield key[len(prefix) :], size
            if len(page) < 500:
                break
            remaining = rows.filter(pk__gt=page[-1][0])

    def listdir(self, path):
        try:
            dirs, files = super().listdir(path)
        except FileNotFoundError:
            if "archive_remote" not in settings.STORAGES:
                raise
            dirs, files = [], []
        directories = {entry for entry in dirs if valid_name(entry)}
        names = {entry for entry in files if valid_name(entry)}
        if "archive_remote" in settings.STORAGES:
            from django.db.models import Case, CharField, F, Value, When
            from django.db.models.functions import StrIndex, Substr
            from .models import File

            # A directory with thousands of descendants only needs one row per
            # immediate child. Keep the snapshot FK filter for scoped lookups.
            prefix = str(path).rstrip("/") + "/" if path else ""
            rows = self.recorded(path) if path else File.objects.all()
            if prefix:
                # SQLite LIKE folds case, but these are literal object keys.
                rows = rows.alias(parent=Substr("path", 1, len(prefix))).filter(parent=prefix)
            slash = StrIndex("relative", Value("/"))
            rows = rows.annotate(relative=Substr("path", len(prefix) + 1), slash=slash)
            child = Case(When(slash__gt=0, then=Substr("relative", 1, slash)), default=F("relative"), output_field=CharField())
            for entry in rows.values_list(child, flat=True).distinct().iterator():
                name = entry.rstrip("/")
                if valid_name(name) and name not in names and name not in directories:
                    (directories if entry.endswith("/") else names).add(name)
        return sorted(directories), sorted(names)

    def chunks(self, name):
        """Read a sequential stream without restoring it into the local archive."""
        try:
            source = super().open(name, "rb")
        except FileNotFoundError:
            with _downloads, self._remote_chunks(name) as chunks:
                yield from chunks
        else:
            with source:
                yield from source.chunks()

    @contextmanager
    def _remote_chunks(self, name, *, follow_links=True):
        from .s3 import ArchiveS3Storage

        backend = self.remote
        if backend is None:
            raise FileNotFoundError(name)
        # django-storages issues two HEADs and spools the GET. A sequential
        # reader can stream a single GET unless it needs decoding or options.
        if isinstance(backend, ArchiveS3Storage) and not backend.gzip and not backend.get_object_parameters(name):
            # During restore a missing key can be a stored symlink. Check that
            # representation before waiting on an upload, otherwise rescan
            # waits on its own claim for every successfully uploaded symlink.
            stream = read_remote(name, lambda: backend.open_body(name)) if follow_links else backend.open_body(name, follow_links=False)
            with stream as body:
                yield body.iter_chunks(chunk_size=1024 * 1024)
        else:
            with read_remote(name, lambda: backend.open(name, "rb")) as remote:
                yield remote.chunks()

    def restore(self, name, *, recorded=True, authorize=None, regular_only=False):
        """Restore the original storage tree, publishing the body before its symlinks."""
        from archivebox.misc.archive_ownership import snapshot_location
        from .s3 import ArchiveS3Storage

        path = Path(self.path(name))
        root, _ = snapshot_location(path)
        if path.is_file() and not path.is_symlink() and path.resolve() == path:
            return path
        if recorded and not self.recorded(name).filter(path=name).exists() and not path.is_symlink():
            raise FileNotFoundError(name)
        # Link and body can be evicted independently. Resolve each edge using
        # the local directory entry first, then the remote one. Never copy a
        # target's bytes into the symlink name or create a file through a symlink.
        links = {}
        remote = self.remote
        for _ in range(16):
            if name in links:
                raise SuspiciousFileOperation("Cyclic archive link")
            current = Path(self.location) / name
            if not current.is_relative_to(root):
                from archivebox.core.collection_dedupe import permitted_shared_file

                # Only permitted_shared_file can authorize a
                # different snapshot. A plain S3 reader must never do so.
                if not permitted_shared_file(root, path, current, storage=self, links=links, authorize=authorize):
                    raise PermissionError(name)
                break
            if current.parent.resolve() != current.parent or (regular_only and current.is_symlink()):
                raise SuspiciousFileOperation(name)
            if current.is_symlink():
                links[name] = os.readlink(current)
                name = link_destination(name, links[name], restoring=True)
                continue
            if current.is_file():
                break
            if isinstance(remote, FileSystemStorage):
                source = Path(remote.path(name))
                if source.parent.resolve() != source.parent:
                    raise SuspiciousFileOperation(name)
                if source.is_symlink():
                    if regular_only:
                        raise PermissionError(name)
                    links[name] = os.readlink(source)
                    name = link_destination(name, links[name], restoring=True)
                    continue
            try:
                with _downloads, self._remote_chunks(name, follow_links=False) as chunks:
                    if not current.parent.is_dir():
                        current.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=current.parent, prefix=".archivebox-", delete=False) as tmp:
                        try:
                            for chunk in chunks:
                                tmp.write(chunk)
                            tmp.close()
                            try:
                                os.link(tmp.name, current)
                            except FileExistsError:
                                if current.is_symlink() or not current.is_file():
                                    raise
                        finally:
                            os.unlink(tmp.name)
            except FileNotFoundError:
                if regular_only:
                    raise
                if isinstance(remote, ArchiveS3Storage):
                    name = read_remote(name, lambda name=name: remote.linked_output(name, links=links))
                elif remote is not None:
                    with remote.open(name + ArchiveS3Storage.link_suffix, "rb") as stored:
                        links[name] = os.fsdecode(stored.read(4096))
                    name = link_destination(name, links[name], restoring=True)
                else:
                    raise
                continue
            break
        else:
            raise SuspiciousFileOperation("Excessive archive links")

        # A concurrent producer wins. Check the exact symlink before reusing
        # it, including when the reader began with a dangling local symlink.
        for alias, target in reversed(links.items()):
            link = Path(self.location) / alias
            if not link.parent.is_dir():
                link.parent.mkdir(parents=True, exist_ok=True)
            # A component followed by ".." may itself be a symlink. The
            # kernel must reach precisely the body we just validated.
            if link.parent.resolve() != link.parent or (link.parent / target).resolve() != current:
                raise SuspiciousFileOperation(alias)
            try:
                link.symlink_to(target)
            except FileExistsError:
                if not link.is_symlink() or os.readlink(link) != target:
                    raise
        return path


# Reserve capacity for local work even while the bucket is unreachable.
DOWNLOAD_WORKERS = 4
_downloads = BoundedSemaphore(DOWNLOAD_WORKERS)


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
