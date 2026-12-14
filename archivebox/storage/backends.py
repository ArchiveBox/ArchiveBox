from pathlib import Path

from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.storage import FileSystemStorage, storages

from archivebox.config.constants import CONSTANTS


def archive_storage():
    # FileField migrations must not serialize a particular collection's local path.
    return storages["archive"]


def valid_name(name):
    return (
        bool(name)
        and "\\" not in name
        and "\x00" not in name
        and all(part.casefold() not in {"", ".", "..", ".persona", ".abx-dl"} for part in name.split("/"))
    )


class ArchiveStorage(FileSystemStorage):
    """Write locally. Only missing reads fall through to the same remote key."""

    @property
    def location(self):
        # Django caches storage instances even when ArchiveBox switches collections.
        return str(CONSTANTS.ARCHIVE_DIR)

    @property
    def remote(self):
        return storages["archive_remote"] if "archive_remote" in settings.STORAGES else None

    def generate_filename(self, filename):
        # Django's default strips punctuation and rewrites spaces, which would
        # silently disconnect saved URLs from the existing objects in B2.
        if not valid_name(filename):
            raise SuspiciousFileOperation(filename)
        return filename

    def get_available_name(self, name, max_length=None):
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

    def _open(self, name, mode="rb"):
        try:
            return super()._open(name, mode)
        except FileNotFoundError:
            if mode not in ("r", "rb", "rt") or self.remote is None:
                raise
            return self.remote.open(name, mode)

    def exists(self, name):
        return super().exists(name) or (self.remote is not None and self.remote.exists(name))

    def size(self, name):
        try:
            return super().size(name)
        except FileNotFoundError:
            if self.remote is None:
                raise
            return self.remote.size(name)

    def listdir(self, path):
        try:
            dirs, files = super().listdir(path)
        except FileNotFoundError:
            if self.remote is None:
                raise
            dirs, files = [], []
        if self.remote is None:
            return dirs, files
        other_dirs, other_files = self.remote.listdir(path)
        return sorted(set(dirs).union(other_dirs) - set(files)), sorted(set(files).union(other_files) - set(dirs))
