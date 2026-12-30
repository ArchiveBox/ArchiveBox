"""Collection-wide Django storage configuration, shared by SQLite and PostgreSQL."""

import base64
import ftplib
import hashlib
import json
import logging
from contextlib import suppress
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from storages.backends.ftp import FTPStorage, FTPStorageException

# Only allow storage classes shipped with django-storages. An admin setting
# must never turn into an arbitrary Python import at server startup.
BACKENDS = {
    "local": ("Local filesystem", ""),
    "s3": ("S3-compatible storage", "archivebox.storage.s3.ArchiveS3Storage"),
    "azure": ("Azure Blob Storage", "archivebox.storage.connection.azure_storage"),
    "gcloud": ("Google Cloud Storage", "archivebox.storage.connection.google_storage"),
    "dropbox": ("Dropbox", "archivebox.storage.connection.dropbox_storage"),
    "sftp": ("SFTP", "archivebox.storage.connection.sftp_storage"),
    "ftp": ("FTP or FTPS", "archivebox.storage.connection.ArchiveFTPStorage"),
}
TOKEN = "_ARCHIVE_STORAGE_TOKEN"


def object_page(remote, prefix, token, *, limit=1000, recursive=True):
    """One recursive listing, or None for hierarchical Django storage."""
    from django.conf import settings
    from datetime import UTC

    if hasattr(remote, "list_page"):
        return remote.list_page(prefix, token, limit=limit)
    # Django listdir flattens Azure paths and can silently truncate Dropbox
    # directories. Use the same SDK clients and configured roots as uploads.
    backend = settings.STORAGES.get("archive_remote", {}).get("BACKEND")
    if backend == BACKENDS["azure"][1]:
        root = remote._normalize_name(prefix).rstrip("/")
        if root:
            root += "/"
        pages = remote.client.list_blobs(name_starts_with=root, results_per_page=limit, timeout=remote.timeout, retry_total=0).by_page(
            continuation_token=token,
        )
        entries = [(prefix + obj.name.removeprefix(root), obj.last_modified, obj.size) for obj in next(pages, ())]
        return entries, pages.continuation_token
    if backend == BACKENDS["gcloud"][1]:
        root = remote._normalize_name(prefix).rstrip("/")
        if root:
            root += "/"
        blobs = remote.bucket.list_blobs(prefix=root, page_token=token, page_size=limit, retry=None)
        entries = [(prefix + obj.name.removeprefix(root), obj.updated, obj.size) for obj in next(blobs.pages, ())]
        return entries, blobs.next_page_token
    if backend == BACKENDS["dropbox"][1]:
        from dropbox.exceptions import ApiError

        root = remote._full_path(prefix).rstrip("/")
        try:
            page = (
                remote.client.files_list_folder_continue(token)
                if token
                else remote.client.files_list_folder(root, recursive=recursive, limit=limit)
            )
        except ApiError as exc:
            if is_missing(exc):
                return [], None
            raise
        # Dropbox can delete a whole folder. Include empty directories
        # when checking direct children of a marked snapshot.
        entries = []
        for obj in page.entries:
            if obj.path_display:
                name = prefix + obj.path_display[len(root) + 1 :]
                if hasattr(obj, "server_modified"):
                    entries.append((name, obj.server_modified.replace(tzinfo=UTC), obj.size))
                else:
                    # A trailing slash lets the scanner see an empty plugin
                    # folder without treating it as a downloadable file.
                    entries.append((name + "/" if recursive else name, None, 0))
        return entries, page.cursor if page.has_more else None
    return None


def is_missing(error, storage=None, name=None):
    """Only accept explicit absence. FTP also uses 550 for denied access."""
    from django.conf import settings

    if isinstance(error, FileNotFoundError):
        return True
    if isinstance(error, FTPStorageException):
        error = error.__context__
    if isinstance(error, ftplib.error_perm):
        if any(text in str(error).lower() for text in ("does not exist", "no such file", "not found", "can't find file")):
            return True
        # Some FTP servers report the same 550/551 for absent and
        # protected files. Only on that error, verify the parent listing.
        if name and isinstance(storage, ArchiveFTPStorage) and str(error).startswith(("550 ", "551 ")):
            parent, _, child = name.rpartition("/")
            storage._start_connection()
            assert storage._connection is not None
            try:
                entries = storage._connection.nlst(parent)
            except ftplib.error_perm as listing_error:
                return is_missing(listing_error)
            return all(entry.rstrip("/").rsplit("/", 1)[-1] != child for entry in entries)
        return False
    backend = settings.STORAGES.get("archive_remote", {}).get("BACKEND")
    if backend == BACKENDS["dropbox"][1]:
        from dropbox.exceptions import ApiError
        from dropbox.files import DeleteError

        if isinstance(error, ApiError):
            reason = error.error
            if isinstance(reason, DeleteError):
                lookup = reason.get_path_lookup() if reason.is_path_lookup() else None
                return lookup is not None and lookup.is_not_found()
            return hasattr(reason, "is_path") and reason.is_path() and reason.get_path().is_not_found()
    if backend == BACKENDS["azure"][1]:
        from azure.core.exceptions import ResourceNotFoundError

        return isinstance(error, ResourceNotFoundError)
    if backend == BACKENDS["gcloud"][1]:
        from google.api_core.exceptions import NotFound

        return isinstance(error, NotFound)
    return False


def delete_if_exists(storage, name, *, directory=False):
    """Another worker can remove any individual entry after we list it."""
    # FTP's exists() and SFTP's delete() can hide permission failures.
    # Issue the removal directly and accept only explicit absence.
    try:
        if isinstance(storage, ArchiveFTPStorage):
            storage._start_connection()
            assert storage._connection is not None
            (storage._connection.rmd if directory else storage._connection.delete)(name)
        elif hasattr(storage, "sftp"):
            (storage.sftp.rmdir if directory else storage.sftp.remove)(storage._remote_path(name))
        else:
            storage.delete(name)
    except Exception as exc:
        if not is_missing(exc, storage, name):
            raise


def remove_tree(path):
    import shutil

    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        # Do not mistake a missing descendant for a completed deletion.
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise


def delete_marked_outputs(storage, root, marker, lost):
    """Remove only descendants of the signed snapshot, keeping its marker."""
    from pathlib import Path
    from django.core.files.storage import FileSystemStorage
    from .backends import valid_name

    if isinstance(storage, FileSystemStorage):
        directory = Path(storage.path(root))
        if directory.resolve() != Path(storage.location).resolve() / root or (directory / Path(marker).name).is_symlink():
            raise ValueError("Snapshot deletion traverses a symlink")
        try:
            children = directory.iterdir()
        except FileNotFoundError:
            return
        for child in children:
            if lost.is_set():
                return
            if child.name != Path(marker).name:
                if child.is_symlink() or not child.is_dir():
                    child.unlink(missing_ok=True)
                else:
                    remove_tree(child)
        return

    prefix = root + "/"
    if hasattr(storage, "iter_objects"):
        # Never follow a historical directory alias into a different snapshot.
        if hasattr(storage, "snapshot_root") and storage.snapshot_root(root) != root:
            raise ValueError("Snapshot deletion traverses a storage alias")
        objects = storage.iter_objects(prefix)
    elif (page := object_page(storage, prefix, None, recursive=False)) is not None:
        while True:
            entries, token = page
            for name, _, _ in entries:
                if lost.is_set():
                    return
                if name not in (marker, prefix) and name.startswith(prefix) and valid_name(name.rstrip("/")):
                    delete_if_exists(storage, name)
            if not token:
                return
            page = object_page(storage, prefix, token, recursive=False)
            assert page is not None
    else:
        # FTP and SFTP delete files separately from directories. Drain
        # leaves first so empty plugin directories cannot retrigger the job.
        def remove_children(directory):
            try:
                children, files = storage.listdir(directory)
            except FileNotFoundError:
                return
            for child in files:
                if lost.is_set():
                    return
                key = directory + "/" + child
                if key != marker and valid_name(child) and "/" not in child:
                    delete_if_exists(storage, key)
            for child in children:
                if lost.is_set():
                    return
                if valid_name(child) and "/" not in child:
                    remove_children(directory + "/" + child)
            if directory != root and not lost.is_set():
                delete_if_exists(storage, directory, directory=True)

        remove_children(root)
        return
    for name, _ in objects:
        if lost.is_set():
            return
        if name not in (marker, prefix) and name.startswith(prefix) and valid_name(name.rstrip("/")):
            delete_if_exists(storage, name)


def cipher(secret):
    key = hashlib.sha256(f"archivebox.storage:{secret}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def remote_config(data):
    return {"BACKEND": BACKENDS[data["provider"]][1], "OPTIONS": data["options"]}


def storage_settings(configs, secret):
    tokens = [config[TOKEN] for config in configs if config.get(TOKEN)]
    if not tokens:
        return {}
    try:
        (token,) = tokens
        data = json.loads(cipher(secret).decrypt(token.encode()))
        if data["provider"] != "local":
            data["remote"] = remote_config(data)
            del data["options"]
        return data
    except (InvalidToken, KeyError, ValueError, TypeError, AttributeError):
        # A restored database may have a different signing key. Keep local
        # captures usable and never send writes to a guessed destination.
        logging.getLogger(__name__).error("Cannot load storage settings. Reconfigure storage in the admin.")
        return {}


def storage_summary(*, saved=False):
    """Show the destination in setup without exposing connection credentials."""
    from django.conf import settings

    from archivebox.config.constants import CONSTANTS
    from archivebox.machine.models import Machine

    managed = settings.ARCHIVE_STORAGE_PROVIDER
    provider = managed or settings.ARCHIVE_STORAGE_ACTIVE_PROVIDER
    upload = settings.ARCHIVE_STORAGE_UPLOAD
    # The collapsed wizard is on every first-run admin page. Only the storage
    # editor needs to read changes saved since this server started.
    if saved and not managed:
        configs = Machine.objects.filter(config__has_key=TOKEN).values_list("config", flat=True)
        data = storage_settings(configs, settings.SECRET_KEY)
        provider = data.get("provider", "local")
        upload = data.get("upload", False)
    return {
        "provider": provider,
        "name": BACKENDS[provider][0],
        "path": CONSTANTS.ARCHIVE_DIR if provider == "local" else None,
        "managed": managed,
        "upload": upload,
    }


def save_connection(data):
    from django.conf import settings
    from django.db import transaction
    from archivebox.machine.models import Machine
    from archivebox.misc.db import sqlite_immediate_transaction_mode

    machine = Machine.current()
    token = cipher(settings.SECRET_KEY).encrypt(json.dumps(data).encode()).decode()
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        # Serialize first-time setup across servers, then keep one shared
        # value on the original Machine even when the next edit lands elsewhere.
        machines = Machine.objects.select_for_update().only("id", "config")
        machines.order_by("pk").first()
        owner = machines.filter(config__has_key=TOKEN).first() or machines.get(pk=machine.pk)
        Machine.objects.filter(pk=owner.pk).update(config={**owner.config, TOKEN: token})


def google_storage(credentials, **options):
    # Load provider SDKs only in processes that actually need remote bytes.
    from google.oauth2.service_account import Credentials
    from storages.backends.gcloud import GoogleCloudStorage

    from .transfers import StorageAdapter

    storage = GoogleCloudStorage(credentials=Credentials.from_service_account_info(credentials), **options)
    StorageAdapter(storage.client._http)
    return storage


def azure_storage(**options):
    from azure.core.pipeline.transport import RequestsTransport
    from requests import Session
    from storages.backends.azure_storage import AzureStorage
    from .transfers import StorageAdapter

    session = Session()
    StorageAdapter(session)
    return AzureStorage(client_options={"transport": RequestsTransport(session=session)}, **options)


def dropbox_storage(**options):
    from storages.backends.dropbox import DropboxStorage
    from .transfers import StorageAdapter

    storage = DropboxStorage(**options)
    StorageAdapter(storage.client._session)
    return storage


def sftp_storage(**options):
    from storages.backends.sftpstorage import SFTPStorage
    from .transfers import TransferStream

    class ArchiveSFTPStorage(SFTPStorage):
        def _save(self, name, content):
            return super()._save(name, TransferStream(content, "upload"))

        # TransferStream forwards the backend handle's attributes dynamically.
        # Only reads pass through the download limit.
        def _read(self, name) -> Any:
            return TransferStream(super()._read(name), "download")

    return ArchiveSFTPStorage(**options)


class ArchiveFTPStorage(FTPStorage):
    def listdir(self, path):
        try:
            return super().listdir(path)
        except FTPStorageException as error:
            # A legacy-only archive has no users/ directory yet. FTP also
            # uses 550 for denied access, so only translate explicit absence.
            if is_missing(error):
                raise FileNotFoundError(path) from error
            raise

    def _save(self, name, content):
        from storages.backends.ftp import FTPStorageFile

        if isinstance(content, FTPStorageFile) and content._storage is self:
            import tempfile
            from django.core.files import File

            # FTPStorage._put_file reads the underlying (initially empty)
            # BytesIO. Spool one object at a time without buffering it in RAM.
            self._start_connection()
            assert self._connection is not None
            assert content.name is not None
            with tempfile.TemporaryFile() as temp:
                self._connection.retrbinary("RETR " + content.name, temp.write)
                temp.seek(0)
                return super()._save(name, File(temp, name=name))
        return super()._save(name, content)

    def sha256(self, name):
        # FTPStorageFile.readinto bypasses its lazy read() and hashes an
        # empty BytesIO. Stream the remote file directly into the digest.
        self._start_connection()
        assert self._connection is not None
        digest = hashlib.sha256()
        self._connection.retrbinary("RETR " + name, digest.update)
        return digest.digest()

    def _mkremdirs(self, path):
        # Parallel uploads frequently create the same prefix. Verify each
        # component after MKD so an existing directory is safe but a denied
        # write or a conflicting file still fails.
        ftp = self._connection
        assert ftp is not None
        root = ftp.pwd()
        try:
            for part in path.split("/"):
                if not part:
                    continue
                try:
                    ftp.cwd(part)
                except ftplib.error_perm:
                    with suppress(ftplib.error_perm):
                        ftp.mkd(part)
                    ftp.cwd(part)
        finally:
            ftp.cwd(root)

    def _start_connection(self):
        try:
            previous = self._connection
            super()._start_connection()
            if self._connection is not previous:
                from .transfers import FTPConnection

                self._connection = FTPConnection(self._connection)
            elif previous is not None:
                # django-storages leaves the session inside a snapshot after a
                # failed RETR or MKD. The next key is relative to the root.
                previous.cwd(self._config["path"])
        except (FTPStorageException, *ftplib.all_errors):
            # django-storages includes the plaintext password in this error.
            raise OSError("FTP connection failed") from None
