"""Portable crawl inputs outside the replayable archive."""

import gzip
import re

from atomicwrites import atomic_write
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils.crypto import salted_hmac

from .backends import archive_storage
from .connection import cipher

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
