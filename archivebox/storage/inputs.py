"""Portable crawl inputs outside the viewable archive."""

import gzip
import hashlib
import json
import logging
import re
from contextlib import nullcontext

from atomicwrites import atomic_write
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils.crypto import salted_hmac

from .backends import archive_storage
from .connection import cipher

logger = logging.getLogger(__name__)

PERSONA_FILES = ("cookies.txt", "auth.json")
PERSONA_KEY = "_ARCHIVE_STORAGE_PERSONA"
PROFILE = "profile.tar"


def _encode(name, data):
    # A bucket reader must not be able to use a persona or swap its
    # encrypted exports between users. Bind the key to the logical object.
    return cipher(f"{settings.SECRET_KEY}:{name}").encrypt(gzip.compress(data, compresslevel=1))


def _decode(name):
    from .s3 import ArchiveS3Storage

    remote = archive_storage().remote
    if remote is None:
        raise OSError("Remote storage is unavailable")
    # Versioned encrypted exports have an exact key. Streaming the body
    # avoids a HEAD, a temporary file and a transfer pool for each read.
    with remote.open_body(name) if isinstance(remote, ArchiveS3Storage) and not remote.gzip else remote.open(name, "rb") as stream:
        return gzip.decompress(cipher(f"{settings.SECRET_KEY}:{name}").decrypt(stream.read()))


def save_object(name, data, *, persona=None):
    remote = archive_storage().remote
    if remote is None:
        raise OSError("Remote storage is unavailable")
    if remote.exists(name):
        return
    try:
        if remote.save(name, ContentFile(_encode(name, data))) != name:
            raise OSError("Storage changed the persona object name")
    finally:
        # A slow PUT can finish after the worker has already verified an
        # empty prefix. Queue another pass even when the PUT timed out.
        if persona is not None and not persona._state.adding and not type(persona).objects.filter(pk=persona.pk).exists():
            from archivebox.machine.models import Machine, Process
            from .cleanup import cleanup_command

            Process.objects.create(
                machine=Machine.current(),
                process_type=Process.TypeChoices.WORKER,
                worker_type="storage-delete",
                cmd=cleanup_command("storage-delete", persona, "", []),
            )
            raise PersonaChanged("Persona deleted during upload")


def publish_persona(persona, filenames=PERSONA_FILES, *, exports=None, changes=None, profile=None):
    """Publish an import from disk or an extension update from request bytes."""
    enabled = settings.ARCHIVE_STORAGE_UPLOAD and "archive_remote" in settings.STORAGES
    if not enabled and exports is None:
        return
    config = persona.config or {}
    updated = {**config, **(changes or {})}
    versions = dict(config.get(PERSONA_KEY, {}))
    if exports is None:
        exports = {}
        for filename in PERSONA_FILES:
            path = persona.path / filename
            if filename in filenames and path.is_file() and not path.is_symlink():
                exports[filename] = path.read_bytes()
    if any(filename not in PERSONA_FILES for filename in exports):
        raise ValueError("Invalid persona export")
    if profile is not None:
        exports = {**exports, PROFILE: profile}
    for filename, data in exports.items():
        if not enabled:
            continue
        version = salted_hmac(f"{persona.pk.hex}/{filename}", data, algorithm="sha256").hexdigest()
        if versions.get(filename) == version:
            continue
        name = f"personas/{persona.pk.hex}/{version}/{filename}"
        save_object(name, data, persona=persona)
        versions[filename] = version
    if versions:
        updated[PERSONA_KEY] = versions
    creating = persona._state.adding
    if creating:
        persona.config = updated
        persona.save()
    if changes is not None:
        persona.ensure_dirs()
    # Snapshot admission can see the new hash as soon as the DB update
    # commits. Hold the same local lock until both exports are in place.
    # Disk imports already hold it and never supply extension changes.
    with persona.lock_runtime_for_crawl() if changes is not None else nullcontext():
        if not creating and updated != config:
            # The previous settings and both versions are one optimistic check.
            # An overlapping sync must never resurrect a field its peer cleared.
            from django.db.models import Q

            previous = Q(config=persona.config) if persona.config is not None else Q(config__isnull=True)
            if not type(persona).objects.filter(previous, pk=persona.pk).update(config=updated):
                raise PersonaChanged("Persona changed during upload")
            persona.config = updated
        if changes is not None:
            if enabled:
                refresh_persona(persona, exports)
            else:
                for filename, data in exports.items():
                    with atomic_write(persona.path / filename, mode="wb", overwrite=True) as stream:
                        stream.write(data)


class PersonaChanged(RuntimeError):
    pass


def refresh_persona(persona, exports=None, *, profile=False):
    """Caller holds the local profile lock. Never write a stale copy back to B2."""
    if "archive_remote" not in settings.STORAGES:
        return
    persona.refresh_from_db(fields=["config"])
    if profile:
        from .personas import refresh_profile

        refresh_profile(persona)
    versions = (persona.config or {}).get(PERSONA_KEY, {})
    pending = {}
    for filename in PERSONA_FILES:
        version = versions.get(filename)
        if not version:
            continue
        path = persona.path / filename
        key = f"{persona.pk.hex}/{filename}"
        if not path.is_symlink() and path.is_file() and salted_hmac(key, path.read_bytes(), algorithm="sha256").hexdigest() == version:
            continue
        data = (exports or {}).get(filename)
        if data is None or salted_hmac(key, data, algorithm="sha256").hexdigest() != version:
            data = persona_file(persona, filename)
        pending[filename] = data
    # Fetch the complete pair before replacing either local template.
    for filename, data in pending.items():
        with atomic_write(persona.path / filename, mode="wb", overwrite=True) as stream:
            stream.write(data)


def sync_personas(previous=None, *, profiles=True):
    from archivebox.personas.models import Persona

    from .cleanup import deleting_persona_names

    current = {}
    deleting = deleting_persona_names()
    for persona in Persona.objects.only("name", "config"):
        if persona.name.casefold() in deleting:
            continue
        try:
            versions = (persona.config or {}).get(PERSONA_KEY, {})
            if not any(name in versions for name in PERSONA_FILES):
                # Bootstrap only an unpublished template. Old replicas are
                # never a source of truth after the first extension update.
                if persona.path.is_dir():
                    publish_persona(persona)
                continue

            # An unchanged pointer and unchanged local files need no B2
            # requests, locks, or repeated reads of large IndexedDB exports.
            def signature(persona=persona):
                stats = []
                for name in PERSONA_FILES:
                    try:
                        info = (persona.path / name).lstat()
                        stats.append((info.st_ino, info.st_ctime_ns, info.st_size))
                    except FileNotFoundError:
                        stats.append(None)
                return persona.name, (persona.config or {}).get(PERSONA_KEY, {}), stats

            state = signature()
            if previous is not None and previous.get(persona.pk) == state:
                current[persona.pk] = state
                continue
            persona.ensure_dirs()
            with persona.lock_runtime_for_crawl():
                refresh_persona(persona)
                current[persona.pk] = signature()
        except Exception:
            logger.exception("Could not sync persona %s", persona.pk)
    if profiles and settings.ARCHIVE_STORAGE_UPLOAD:
        from .personas import sync_profiles

        sync_profiles()
    return current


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


def prepare_persona(persona):
    from .personas import refresh_profile

    if not persona._state.adding and "archive_remote" in settings.STORAGES:
        # A queued crawl may have loaded its Persona before an extension
        # update. Pin the entire template once, before starting any snapshots.
        persona = type(persona).objects.only("name", "config").get(pk=persona.pk)
        refresh_profile(persona)
    return persona


def stage_persona(persona, runtime_root):
    from .personas import copy_extras

    copy_extras(persona.path, runtime_root)
    for filename in PERSONA_FILES:
        data = persona_file(persona, filename)
        if data is not None:
            with atomic_write(runtime_root / filename, mode="wb", overwrite=True) as stream:
                stream.write(data)


def refresh_cookies(persona, root):
    # Versioned remote objects are already pinned by the joined Persona.
    # Local exports need the publisher's lock to read a consistent pair.
    with nullcontext() if "archive_remote" in settings.STORAGES else persona.lock_runtime_for_crawl():
        jar = persona_file(persona, "cookies.txt")
        auth = persona_file(persona, "auth.json")
    # Keep origins, IndexedDB and other non-cookie state pinned.
    if auth is not None:
        path = root / "auth.json"
        pinned = json.loads(path.read_bytes()) if path.exists() else {}
        latest = json.loads(auth)
        pinned["cookies"] = latest.get("cookies", [])
        if "SOURCE" in latest:
            pinned["SOURCE"] = latest["SOURCE"]
        with atomic_write(path, overwrite=True) as stream:
            json.dump(pinned, stream)
    if jar is not None:
        with atomic_write(root / "cookies.txt", mode="wb", overwrite=True) as stream:
            stream.write(jar)


def sync_sources(previous=None):
    """Mirror immutable import originals. Queued crawls use Crawl.urls directly."""
    import stat
    from collections import defaultdict
    from itertools import batched
    from pathlib import Path

    from archivebox.config.constants import CONSTANTS

    from .backends import valid_name
    from .maintenance import remote_files
    from .s3 import ArchiveS3Storage
    from django_filesystem_migrations.uploads import small_uploads
    from django_filesystem_migrations.storage import fingerprint

    storage = archive_storage()
    root = CONSTANTS.SOURCES_DIR
    if not settings.ARCHIVE_STORAGE_UPLOAD or (remote := storage.remote) is None or root.is_symlink():
        return
    root.mkdir(parents=True, exist_ok=True)
    versions = defaultdict(dict)
    # B2 lacks conditional create. Including the keyed digest keeps identically
    # named imports on different hosts from overwriting each other.
    for name, size in remote_files(remote, "sources/"):
        prefix, version, relative = name.split("/", 2) if name.count("/") >= 2 else ("", "", "")
        if prefix == "sources" and re.fullmatch("[a-f0-9]{64}", version) and valid_name(relative):
            versions[relative][version] = size

    current = {}

    def sync(relative):
        path = root / relative
        if any(part.startswith(".") for part in Path(relative).parts) or path.resolve() != root.resolve() / relative or path.is_symlink():
            return
        known = versions.get(relative, {})
        if path.is_file():
            key = f"sources/{relative}"
            # Stream the first check after a restart. Reading a large export
            # into bytes can leave an entire copy allocated on each pool thread.
            signature = local.get(relative)
            if known and signature and signature[2] > 256 * 1024:
                with path.open("rb") as source:
                    version = hashlib.file_digest(source, lambda: salted_hmac(key, b"", algorithm="sha256")).hexdigest()
                if version in known:
                    return version
            # The path can change during the check. Always derive a new object's
            # version from the exact bytes that will be encrypted below.
            data = path.read_bytes()
            version = salted_hmac(key, data, algorithm="sha256").hexdigest()
            if version not in known:
                name = f"sources/{version}/{relative}"
                if remote.save(name, ContentFile(_encode(name, data))) != name:
                    raise OSError("Storage changed the source object name")
            return version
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
            version = sync(relative)
            # An import can be replaced between enumeration and reading.
            # Never associate its version with a different directory entry.
            if version and relative in local and fingerprint((root / relative).lstat()) == local[relative]:
                current[relative] = local[relative], version
        except Exception:
            logger.exception("Could not mirror source %s", relative)

    local = {}
    for path in root.rglob("*"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            local[path.relative_to(root).as_posix()] = fingerprint(info)
    # Large encrypted imports require several buffers. Only parallelize small
    # files, sharing the existing S3 pool with snapshots in bounded batches.
    for group in batched(local.keys() | versions.keys(), 32):
        pending = []
        for relative in group:
            if not valid_name(relative):
                continue
            # Avoid reopening every import on each full scan. Reuse a digest
            # only while the local fingerprint and the freshly listed remote
            # version agree. Dropped keys and same-size edits need a real read.
            signature = local.get(relative)
            known = versions.get(relative, {})
            prior = previous.get(relative) if previous else None
            if prior and signature == prior[0] and prior[1] in known:
                current[relative] = prior
                continue
            size = signature[2] if signature else max(known.values(), default=0)
            if isinstance(storage.remote, ArchiveS3Storage) and size <= 256 * 1024:
                pending.append(small_uploads.submit(mirror, relative))
            else:
                mirror(relative)
        for future in pending:
            future.result()
    return current
