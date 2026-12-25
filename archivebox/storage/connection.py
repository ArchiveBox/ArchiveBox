"""Collection-wide Django storage configuration, shared by SQLite and PostgreSQL."""

import base64
import ftplib
import hashlib
import json
import logging
from contextlib import suppress

from cryptography.fernet import Fernet, InvalidToken
from storages.backends.ftp import FTPStorage, FTPStorageException

# Only allow storage classes shipped with django-storages. An admin setting
# must never turn into an arbitrary Python import at server startup.
BACKENDS = {
    "local": ("Local filesystem", ""),
    "s3": ("S3-compatible storage", "archivebox.storage.s3.ArchiveS3Storage"),
    "azure": ("Azure Blob Storage", "storages.backends.azure_storage.AzureStorage"),
    "gcloud": ("Google Cloud Storage", "archivebox.storage.connection.google_storage"),
    "dropbox": ("Dropbox", "storages.backends.dropbox.DropboxStorage"),
    "sftp": ("SFTP", "storages.backends.sftpstorage.SFTPStorage"),
    "ftp": ("FTP or FTPS", "archivebox.storage.connection.ArchiveFTPStorage"),
}
TOKEN = "_ARCHIVE_STORAGE_TOKEN"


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

    return GoogleCloudStorage(credentials=Credentials.from_service_account_info(credentials), **options)


class ArchiveFTPStorage(FTPStorage):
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
            if previous is not None and previous is self._connection:
                # django-storages leaves the session inside a snapshot after a
                # failed RETR or MKD. The next key is relative to the root.
                previous.cwd(self._config["path"])
        except (FTPStorageException, *ftplib.all_errors):
            # django-storages includes the plaintext password in this error.
            raise OSError("FTP connection failed") from None
