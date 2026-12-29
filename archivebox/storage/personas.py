"""Encrypted directory transfers for saved personas and pinned Chrome extensions."""

import hashlib
import json
import os
import re
import shutil
import stat
import tarfile
import tempfile
from contextlib import nullcontext, suppress
from pathlib import Path

from atomicwrites import atomic_write
from django.conf import settings
from django.utils.crypto import salted_hmac

from .backends import archive_storage
from .inputs import PERSONA_FILES, PERSONA_KEY, PROFILE, PersonaChanged, _decode, logger, publish_persona, save_object

MARKER = ".archivebox-persona"
# These belong to the local browser or to the individual crawl. The two
# exports have their own versions so extension updates stay small and fast.
LOCAL = {MARKER, ".archivebox-crawl-profile.lock", ".browser", "persona_name.txt", "template_dir.txt", "chrome_binary.txt", *PERSONA_FILES}


def entries(root, *, persona=True):
    def walk(directory):
        for path in sorted(directory.iterdir()):
            if persona and directory == root and path.name in LOCAL:
                continue
            if directory == root / "chrome_profile" and path.name in {
                "SingletonLock",
                "SingletonCookie",
                "SingletonSocket",
                "DevToolsActivePort",
            }:
                continue
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                yield path, info
                yield from walk(path)
            elif stat.S_ISREG(info.st_mode):
                yield path, info

    if root.is_symlink():
        raise ValueError("Refusing to mirror a linked persona directory")
    yield from walk(root)


def inventory(root):
    signature = hashlib.sha256()
    populated = False
    for path, info in entries(root):
        # Ignore directory timestamps. Chrome creates and removes local locks
        # there, and ensure_dirs creates two empty folders on every new peer.
        file = stat.S_ISREG(info.st_mode)
        populated |= file
        signature.update(os.fsencode(path.relative_to(root)) + b"\0")
        if file:
            signature.update(f"{info.st_ino}:{info.st_ctime_ns}:{info.st_size}\0".encode())
    return signature.hexdigest(), populated


def upload_directory(root, prefix, *, persona):
    # Pack small files together, but never feed a whole multi-GB profile to
    # Fernet. Spill the tar to the data volume rather than the runtime tmpfs.
    parts = []
    with tempfile.TemporaryFile(dir=root.parent) as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path, info in entries(root, persona=persona):
                member = tarfile.TarInfo(path.relative_to(root).as_posix())
                member.mode = stat.S_IMODE(info.st_mode) & 0o700
                member.mtime = info.st_mtime
                if stat.S_ISDIR(info.st_mode):
                    member.type = tarfile.DIRTYPE
                    archive.addfile(member)
                else:
                    member.size = info.st_size
                    with path.open("rb") as source:
                        if not os.path.samestat(info, os.fstat(source.fileno())):
                            raise PersonaChanged("File replaced during profile upload")
                        archive.addfile(member, source)
        stream.seek(0)
        while data := stream.read(8 * 1024**2):
            digest = salted_hmac(prefix, data, algorithm="sha256").hexdigest()
            save_object(f"{prefix}/{digest}/part", data, persona=persona)
            parts.append(digest)
    return json.dumps(parts).encode()


def download_directory(root, prefix, manifest, *, persona=True):
    with tempfile.TemporaryFile(dir=root.parent) as stream:
        for digest in json.loads(_decode(manifest)):
            if not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Invalid profile part")
            stream.write(_decode(f"{prefix}/{digest}/part"))
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            for member in archive:
                parts = Path(member.name).parts
                if not parts or (persona and parts[0] in LOCAL) or not (member.isfile() or member.isdir()):
                    raise ValueError("Invalid profile member")
                archive.extract(member, root, filter="data")


def local_version(root):
    try:
        return json.loads((root / MARKER).read_bytes())
    except FileNotFoundError:
        return None, None


def mark(root, version, signature):
    with atomic_write(root / MARKER, overwrite=True) as stream:
        json.dump([version, signature], stream)


def refresh_profile(persona):
    """Install the pinned directory before Chrome clones it. Caller holds the local lock."""
    version = (persona.config or {}).get(PERSONA_KEY, {}).get(PROFILE)
    root = persona.path
    if not version or local_version(root)[0] == version:
        return
    if root.is_symlink():
        raise ValueError("Refusing to replace a linked persona directory")
    if os.path.lexists(root / "chrome_profile/SingletonLock"):
        raise PersonaChanged("Close the persona browser before refreshing its profile")
    if not re.fullmatch("[0-9a-f]{64}", version):
        raise ValueError("Invalid profile version")
    prefix = f"personas/{persona.pk.hex}"
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=f".{persona.pk.hex}-restore-") as directory:
        stage = Path(directory)
        download_directory(stage, prefix, f"{prefix}/{version}/{PROFILE}")
        # A failed download leaves the previous template intact. Preserve
        # unpublished local edits separately if another node won the race.
        signature, populated = inventory(root)
        backup = Path(tempfile.mkdtemp(dir=root.parent, prefix=f".{persona.pk.hex}-"))
        moved = []
        try:
            for path in root.iterdir():
                if path.name not in LOCAL:
                    path.rename(backup / path.name)
            for path in stage.iterdir():
                moved.append(path.rename(root / path.name))
            previous = local_version(root)[1]
            mark(root, version, inventory(root)[0])
        except BaseException:
            for path in moved:
                path.rename(stage / path.name)
            for path in backup.iterdir():
                path.rename(root / path.name)
            raise
        if not populated or previous == signature:
            shutil.rmtree(backup)
        else:
            logger.warning("Preserved unpublished files for persona %s at %s", persona.pk, backup)


def publish_profile(persona, filenames=(), *, background=False):
    if not settings.ARCHIVE_STORAGE_UPLOAD or "archive_remote" not in settings.STORAGES:
        return
    root = persona.path
    signature, populated = inventory(root)
    version, previous = local_version(root)
    if version != (persona.config or {}).get(PERSONA_KEY, {}).get(PROFILE):
        raise PersonaChanged("A newer profile is available")
    if previous == signature or (not version and not populated):
        if filenames:
            publish_persona(persona, filenames)
        return
    data = upload_directory(root, f"personas/{persona.pk.hex}", persona=persona)
    # A background transfer can overlap an extension sync. Keep that newer
    # pair, but never publish over a different profile or an unfinished edit.
    with persona.lock_runtime_for_crawl() if background else nullcontext():
        if background:
            persona.refresh_from_db(fields=["config"])
            if version != (persona.config or {}).get(PERSONA_KEY, {}).get(PROFILE):
                raise PersonaChanged("A newer profile is available")
        if os.path.lexists(root / "chrome_profile/SingletonLock") or inventory(root)[0] != signature:
            raise PersonaChanged("Profile changed during upload")
        publish_persona(persona, filenames, profile=data)
        mark(root, persona.config[PERSONA_KEY][PROFILE], signature)


def sync_profiles():
    from archivebox.personas.models import Persona
    from .cleanup import deleting_persona_names

    try:
        sync_extensions(os.environ, publish=True)
    except Exception:
        logger.exception("Could not mirror pinned extensions")

    deleting = deleting_persona_names()
    for persona in Persona.objects.only("name", "config"):
        if persona.name.casefold() in deleting:
            continue
        try:
            version = (persona.config or {}).get(PERSONA_KEY, {}).get(PROFILE)
            if not version and not persona.path.is_dir():
                continue
            if os.path.lexists(persona.path / "chrome_profile/SingletonLock"):
                continue
            if local_version(persona.path)[0] != version:
                persona.ensure_dirs()
                with persona.lock_runtime_for_crawl():
                    persona.refresh_from_db(fields=["config"])
                    refresh_profile(persona)
            else:
                # Slow uploads must not block extension updates or crawl
                # startup. Recheck local metadata and CAS the DB pointer.
                publish_profile(persona, background=True)
        except Exception:
            logger.exception("Could not sync profile %s", persona.pk)


def copy_extras(source, destination):
    # The Chrome plugin owns profile preparation, including cache filtering.
    # Copy other saved inputs, never following links outside the persona.
    for path in source.iterdir():
        if path.name in LOCAL or path.name == "chrome_profile" or path.is_symlink():
            continue
        target = destination / path.name
        if path.is_dir():
            for item, info in entries(path, persona=False):
                output = target / item.relative_to(path)
                if stat.S_ISDIR(info.st_mode):
                    output.mkdir(parents=True, exist_ok=True)
                else:
                    output.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, output)
            target.mkdir(exist_ok=True)
        elif path.is_file():
            shutil.copy2(path, target)


def sync_extensions(environment, *, publish=False):
    """Mirror explicitly pinned, collection-local builds independently of the selected persona."""
    from archivebox.config.constants import CONSTANTS

    if "archive_remote" not in settings.STORAGES:
        return
    for key, value in environment.items():
        if not key.endswith("_EXTENSION_DIR") or not value:
            continue
        # Only operator-configured builds under DATA_DIR are eligible. A
        # persona, API payload or remote listing cannot choose a code path.
        root = Path(value)
        parent = CONSTANTS.DATA_DIR / (key.removesuffix("_EXTENSION_DIR").lower() + "-extensions")
        if root.parent != parent or root.name == ".." or root.is_symlink() or parent.is_symlink():
            continue
        if not publish and (root / "archivebox-build.json").is_file():
            continue
        build = root.relative_to(CONSTANTS.DATA_DIR).as_posix()
        prefix = "extensions/" + salted_hmac("extensions", build, algorithm="sha256").hexdigest()
        manifest = f"{prefix}/build.tar"
        remote = archive_storage().remote
        if remote is None:
            continue
        if remote.exists(manifest):
            if root.exists() and any(root.iterdir()):
                continue
            parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=parent) as directory:
                stage = Path(directory)
                download_directory(stage, prefix, manifest, persona=False)
                # Concurrent starts may have finished restoring the same build.
                if not root.exists() or not any(root.iterdir()):
                    stage.rename(root)
        elif (
            publish
            and settings.ARCHIVE_STORAGE_UPLOAD
            and all((root / name).is_file() for name in ("archivebox-build.json", "manifest.json"))
        ):
            save_object(manifest, upload_directory(root, prefix, persona=None))


def delete_local_persona(pk, name, lost):
    from archivebox.config.common import get_config
    from archivebox.config.constants import CONSTANTS
    from archivebox.misc.db import require_writable
    from archivebox.personas.models import Persona, fcntl

    if Persona.objects.filter(pk=pk).exists():
        return
    require_writable()

    def remove(path):
        if lost.is_set():
            return
        try:
            if stat.S_ISDIR(path.lstat().st_mode):
                # Chrome can recreate cookies on shutdown. Wait for the local
                # browser, but don't strand a copy with a stale SingletonLock.
                profile = path / "chrome_profile"
                lock = profile / "SingletonLock"
                if not profile.is_symlink() and lock.is_symlink():
                    import psutil

                    pid = os.readlink(lock).rsplit("-", 1)[-1]
                    if pid.isdecimal() and psutil.pid_exists(int(pid)):
                        try:
                            args = psutil.Process(int(pid)).cmdline()
                        except psutil.NoSuchProcess:
                            args = []
                        if f"--user-data-dir={profile}" in args:
                            raise PermissionError(f"Chrome still owns {profile}")
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            # A shared profile or a completed crawl may have disappeared.
            if os.path.lexists(path):
                raise

    # A peer can still have the old spelling after a rename. Only touch
    # another directory if its local profile lock identifies this exact UUID.
    # A shared disk may already contain a newly created namesake.
    root = CONSTANTS.PERSONAS_DIR
    directory = Persona.directory_name(name)
    replacement = Persona.find_named(name)
    try:
        paths = list(root.iterdir())
    except FileNotFoundError:
        paths = []
    for path in paths:
        if path.name.startswith(f".{pk}-"):
            remove(path)
            continue
        named = path.name == directory and replacement is None
        if path.is_symlink() or not path.is_dir():
            if named:
                remove(path)
            continue
        lock = path / ".archivebox-crawl-profile.lock"
        if not lock.is_symlink() and lock.is_file():
            try:
                stream = lock.open("rb")
            except FileNotFoundError:
                if os.path.lexists(path):
                    raise
                continue
            with stream:
                owner = stream.read(33)
                if owner != pk.encode() and (owner or not named):
                    continue
                # Defer rather than race an import or a runtime clone. The
                # job remains queued until the owner releases its local lock.
                if fcntl is not None:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                remove(path)
        elif named:
            remove(path)

    # The FK is SET_NULL by now, and interrupted runs may have no DB row
    # left. Visit only the local runtime layout, never the archive mount.
    def directories(parent):
        try:
            if stat.S_ISDIR(parent.lstat().st_mode):
                for path in parent.iterdir():
                    if re.fullmatch("[0-9a-f]{32}", path.name) and not path.is_symlink() and path.is_dir():
                        yield path
        except FileNotFoundError:
            return

    def remove_runtime(parent):
        folder = parent / ".persona"
        if not folder.is_symlink():
            remove(folder / name)

    for crawl in directories(Path(get_config().TMP_DIR) / "personas"):
        remove_runtime(crawl)
        for snapshot in directories(crawl / "snapshots"):
            remove_runtime(snapshot)


def delete_remote_persona(remote, pk, lost):
    from archivebox.misc.db import require_writable
    from archivebox.uuid_compat import compact_uuid
    from django.core.files.storage import FileSystemStorage
    from .connection import BACKENDS, delete_if_exists, remove_tree
    from .maintenance import remote_files
    from .s3 import ArchiveS3Storage

    # Pointers in Persona.config only identify the latest exports. Include
    # superseded manifests, content-addressed parts and incomplete uploads.
    prefix = f"personas/{compact_uuid(pk).hex}/"
    require_writable()
    if isinstance(remote, FileSystemStorage):
        # Django's listdir follows directory symlinks. Remove only the UUID
        # tree itself, without descending into a linked sibling.
        path = Path(remote.path(prefix))
        if path.parent.is_symlink():
            raise ValueError("Linked remote personas directory")
        if path.is_symlink():
            path.unlink(missing_ok=True)
        else:
            remove_tree(path)
        return
    if isinstance(remote, ArchiveS3Storage):
        remote.delete_persona(prefix, lost)
        return
    backend = settings.STORAGES["archive_remote"]["BACKEND"]
    if backend == BACKENDS["gcloud"][1]:
        from google.api_core.exceptions import NotFound

        # Deleting the live key alone leaves noncurrent generations intact.
        root = remote._normalize_name(prefix).rstrip("/") + "/"
        for blob in remote.bucket.list_blobs(prefix=root, versions=True):
            if lost.is_set():
                return
            with suppress(NotFound):
                blob.delete()
        if next(iter(remote.bucket.list_blobs(prefix=root, versions=True)), None) is not None:
            raise OSError(f"Remote generations remain in {prefix}")
        return
    if backend == BACKENDS["azure"][1]:
        from azure.core.exceptions import ResourceNotFoundError

        # Azure listdir returns full blob names including the location.
        # Deleting a current blob can turn it into a historical version.
        root = remote._get_valid_path(prefix) + "/"
        for blob in remote.client.list_blobs(name_starts_with=root):
            if lost.is_set():
                return
            with suppress(ResourceNotFoundError):
                remote.client.delete_blob(blob.name, delete_snapshots="include")
        for blob in remote.client.list_blobs(name_starts_with=root, include=["versions"]):
            if lost.is_set():
                return
            with suppress(ResourceNotFoundError):
                remote.client.delete_blob(blob.name, version_id=blob.version_id)
        if next(iter(remote.client.list_blobs(name_starts_with=root, include=["versions"])), None) is not None:
            raise OSError(f"Remote versions remain in {prefix}")
        return
    if backend == BACKENDS["dropbox"][1]:
        # Dropbox deletes a folder recursively, while listdir returns only one page.
        delete_if_exists(remote, prefix.rstrip("/"))
        return

    for name, _ in remote_files(remote, prefix, sizes=False):
        if lost.is_set():
            return
        delete_if_exists(remote, name)
    # A late upload can still appear while we drain the listing.
    if next(remote_files(remote, prefix, sizes=False), None) is not None:
        raise OSError(f"Remote files remain in {prefix}")
