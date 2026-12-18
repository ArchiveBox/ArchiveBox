"""Portable crawl inputs outside the replayable archive."""

import gzip
import logging
import re

from atomicwrites import atomic_write
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils.crypto import salted_hmac

from .backends import archive_storage
from .connection import cipher

logger = logging.getLogger(__name__)

PERSONA_FILES = ("cookies.txt", "auth.json")
PERSONA_KEY = "_ARCHIVE_STORAGE_PERSONA"


def _encode(name, data):
    # A bucket reader must not be able to use a persona or swap its
    # encrypted exports between users. Bind the key to the logical object.
    return cipher(f"{settings.SECRET_KEY}:{name}").encrypt(gzip.compress(data, compresslevel=1))


def _decode(name):
    with archive_storage().remote.open(name, "rb") as stream:
        return gzip.decompress(cipher(f"{settings.SECRET_KEY}:{name}").decrypt(stream.read()))


def publish_persona(persona, filenames=PERSONA_FILES):
    if not settings.ARCHIVE_STORAGE_UPLOAD or "archive_remote" not in settings.STORAGES or persona._state.adding:
        return
    config = persona.config or {}
    versions = dict(config.get(PERSONA_KEY, {}))
    for filename in PERSONA_FILES:
        path = persona.path / filename
        if filename not in filenames or not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        version = salted_hmac(f"{persona.pk.hex}/{filename}", data, algorithm="sha256").hexdigest()
        if versions.get(filename) == version:
            continue
        name = f"personas/{persona.pk.hex}/{version}/{filename}"
        remote = archive_storage().remote
        # A previous export may have the same contents. It is immutable,
        # including when two nodes publish identical imports concurrently.
        if not remote.exists(name):
            if remote.save(name, ContentFile(_encode(name, data))) != name:
                raise OSError("Storage changed the persona object name")
        versions[filename] = version
    if not versions or versions == config.get(PERSONA_KEY):
        return
    # Publish both references together after the uploads, without holding a
    # lock during network I/O or overwriting a concurrent settings edit.
    updated = {**config, PERSONA_KEY: versions}
    if not type(persona).objects.filter(pk=persona.pk, config=persona.config).update(config=updated):
        raise RuntimeError("Persona changed during upload")
    persona.config = updated


def persona_file(persona, filename):
    if filename not in PERSONA_FILES:
        raise ValueError(filename)
    version = (persona.config or {}).get(PERSONA_KEY, {}).get(filename)
    path = persona.path / filename
    local = path.read_bytes() if not path.is_symlink() and path.is_file() else None
    if not version:
        return local
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("Invalid persona version")
    if local is not None and salted_hmac(f"{persona.pk.hex}/{filename}", local, algorithm="sha256").hexdigest() == version:
        return local
    # Never silently substitute an older local login for a missing export.
    return _decode(f"personas/{persona.pk.hex}/{version}/{filename}")


def stage_persona(persona, runtime_root):
    for filename in PERSONA_FILES:
        data = persona_file(persona, filename)
        if data is not None:
            with atomic_write(runtime_root / filename, mode="wb", overwrite=True) as stream:
                stream.write(data)


def sync_sources():
    """Mirror immutable import originals. Queued crawls use Crawl.urls directly."""
    from collections import defaultdict
    from itertools import batched
    from pathlib import Path

    from archivebox.config.constants import CONSTANTS

    from .backends import valid_name
    from .maintenance import remote_files
    from .s3 import ArchiveS3Storage
    from .workers import _small_s3_uploads

    storage = archive_storage()
    root = CONSTANTS.SOURCES_DIR
    if not settings.ARCHIVE_STORAGE_UPLOAD or storage.remote is None or root.is_symlink():
        return
    root.mkdir(parents=True, exist_ok=True)
    versions = defaultdict(dict)
    # B2 lacks conditional create. Including the keyed digest keeps identically
    # named imports on different hosts from overwriting each other.
    for name, size in remote_files(storage.remote, "sources/"):
        prefix, version, relative = name.split("/", 2) if name.count("/") >= 2 else ("", "", "")
        if prefix == "sources" and re.fullmatch("[a-f0-9]{64}", version) and valid_name(relative):
            versions[relative][version] = size

    def sync(relative):
        path = root / relative
        if any(part.startswith(".") for part in Path(relative).parts) or path.resolve() != root.resolve() / relative or path.is_symlink():
            return
        known = versions.get(relative, {})
        if path.is_file():
            data = path.read_bytes()
            version = salted_hmac(f"sources/{relative}", data, algorithm="sha256").hexdigest()
            if version not in known:
                name = f"sources/{version}/{relative}"
                if storage.remote.save(name, ContentFile(_encode(name, data))) != name:
                    raise OSError("Storage changed the source object name")
        elif not path.exists() and len(known) == 1:
            version = next(iter(known))
            data = _decode(f"sources/{version}/{relative}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with atomic_write(path, mode="wb", overwrite=False) as stream:
                stream.write(data)
        elif len(known) > 1:
            raise FileExistsError(f"Multiple archived versions of {relative}")

    def mirror(relative):
        try:
            sync(relative)
        except Exception:
            logger.exception("Could not mirror source %s", relative)

    local = {path.relative_to(root).as_posix(): path.stat().st_size for path in root.rglob("*") if not path.is_symlink() and path.is_file()}
    # Large encrypted imports require several buffers. Only parallelize small
    # files, sharing the existing S3 pool with snapshots in bounded batches.
    for group in batched(local.keys() | versions.keys(), 32):
        pending = []
        for relative in group:
            if not valid_name(relative):
                continue
            size = local.get(relative, max(versions.get(relative, {}).values(), default=0))
            if isinstance(storage.remote, ArchiveS3Storage) and size <= 256 * 1024:
                pending.append(_small_s3_uploads.submit(mirror, relative))
            else:
                mirror(relative)
        for future in pending:
            future.result()
