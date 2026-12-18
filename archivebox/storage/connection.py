"""Collection-wide Django storage configuration, shared by SQLite and PostgreSQL."""

import base64
import hashlib
import json
import logging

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
    "libcloud": ("Apache Libcloud", "storages.backends.apache_libcloud.LibCloudStorage"),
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
    def _start_connection(self):
        try:
            super()._start_connection()
        except FTPStorageException:
            # django-storages includes the plaintext password in this error.
            raise OSError("FTP connection failed") from None
