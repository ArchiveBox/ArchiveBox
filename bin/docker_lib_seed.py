#!/usr/bin/env python3
"""Keep a collection's ABXPKG_LIB_DIR in step with the image's preinstalled dependencies.

The Docker build installs every plugin dependency into ARCHIVEBOX_LIB_SEED_DIR
(/opt/archivebox/lib). At runtime ArchiveBox uses a lib dir inside the
collection instead, so the root filesystem can be read-only and dependencies
installed later persist with the collection. The entrypoint runs ``sync`` as
the archivebox user on every start. It copies the seed into the lib dir when
the lib dir is missing, empty, reached through the old link to the seed, or a
copy of a different image's seed. Anything else in the lib dir is left alone.

Package managers write absolute paths into what they install (venv shebangs,
pnpm's .modules.yaml and .bin shims, extension metadata). After copying, the
seed path is rewritten to the lib dir's in text files and absolute symlinks,
so the copy never runs anything from the seed. abxpkg's derived.env caches
record those paths in their keys and are left out; abxpkg rebuilds them on
first use.

``prepare`` runs once at the end of the image build. It makes the seed
readable by any UID, so a remapped PUID can copy it, and records its identity
and size in the seed's info file.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import mmap
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

INFO_FILENAME = ".archivebox-lib-seed.json"
COPYING_FILENAME = ".archivebox-lib-seed.copying"
LOCK_FILENAME = ".archivebox-lib-seed.lock"
# abxpkg's per-provider/package resolution caches. They record the seed's
# absolute paths in their keys, so they are rebuilt rather than rewritten.
CACHE_FILENAME = "derived.env"
SEED_ONLY_FILENAMES = {INFO_FILENAME, COPYING_FILENAME, LOCK_FILENAME}
# abxpkg keeps package-manager caches in <lib>/cache/<provider>. They are not
# installed dependencies, and their entries differ between otherwise
# identical builds, so they do not count towards the seed's identity.
CACHE_DIRNAME = "cache"
# Leave room for the derived caches and small writes after the copy.
FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024
HASH_CHUNK_BYTES = 1024 * 1024


# Exit status when the lib dir cannot be replaced by this UID, typically a
# copy made under a previous PUID. The entrypoint removes it as root and runs
# the copy again as the new user.
EXIT_LIB_DIR_NOT_WRITABLE = 75


class SeedError(Exception):
    pass


class LibDirNotWritableError(SeedError):
    pass


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def walk_entries(root: Path) -> Iterator[Path]:
    """Yield every path below root in a stable order, without following links."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        directory = Path(dirpath)
        for name in sorted(dirnames + filenames):
            yield directory / name


def is_seed_metadata(root: Path, path: Path) -> bool:
    return path.parent == root and path.name in SEED_ONLY_FILENAMES


def seed_identity(seed_dir: Path) -> tuple[str, int]:
    """Hash the seed's names, types, modes, link targets and contents, and size it.

    Timestamps and abxpkg's caches are left out, so a rebuild that installs
    the same dependencies keeps the same identity and collections are not
    copied again.
    """
    digest = hashlib.sha256()
    seen_inodes: set[tuple[int, int]] = set()
    disk_bytes = 0
    cache_dir = seed_dir / CACHE_DIRNAME
    for path in walk_entries(seed_dir):
        entry = path.lstat()
        inode = (entry.st_dev, entry.st_ino)
        if inode not in seen_inodes:
            seen_inodes.add(inode)
            disk_bytes += entry.st_blocks * 512
        if is_seed_metadata(seed_dir, path) or path.name == CACHE_FILENAME:
            continue
        if path == cache_dir or cache_dir in path.parents:
            continue
        relative = path.relative_to(seed_dir).as_posix()
        mode = stat.S_IMODE(entry.st_mode)
        if stat.S_ISLNK(entry.st_mode):
            record = f"l\0{relative}\0{os.readlink(path)}\n"
            digest.update(record.encode())
            continue
        if stat.S_ISDIR(entry.st_mode):
            record = f"d\0{relative}\0{mode:o}\n"
            digest.update(record.encode())
            continue
        record = f"f\0{relative}\0{mode:o}\0{entry.st_size}\0"
        digest.update(record.encode())
        with path.open("rb") as file:
            for chunk in iter(lambda: file.read(HASH_CHUNK_BYTES), b""):
                digest.update(chunk)
        digest.update(b"\n")
    return digest.hexdigest(), disk_bytes


def make_readable_by_all(seed_dir: Path) -> int:
    """Let any UID read the seed, so a remapped PUID can copy it.

    Only entries that lack read (or, for directories, search) permission are
    changed: changing an entry copies it into the new image layer. Execute
    bits need no change, since the copy keeps its mode and belongs to the
    UID that made it.
    """
    changed = 0
    for path in walk_entries(seed_dir):
        entry = path.lstat()
        if stat.S_ISLNK(entry.st_mode):
            continue
        mode = stat.S_IMODE(entry.st_mode)
        wanted = mode | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
        if stat.S_ISDIR(entry.st_mode):
            wanted |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        if wanted != mode:
            path.chmod(wanted)
            changed += 1
    return changed


def read_info(lib_dir: Path) -> dict | None:
    info_path = lib_dir / INFO_FILENAME
    try:
        info_text = info_path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        info = json.loads(info_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(info, dict):
        return None
    return info


def write_info(lib_dir: Path, info: dict) -> None:
    info_path = lib_dir / INFO_FILENAME
    temp_path = lib_dir / f"{INFO_FILENAME}.tmp"
    temp_path.write_text(json.dumps(info, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp_path, info_path)


def prepare(seed_dir: Path) -> None:
    changed = make_readable_by_all(seed_dir)
    seed_id, disk_bytes = seed_identity(seed_dir)
    info = {"id": seed_id, "bytes": disk_bytes, "seed_dir": str(seed_dir)}
    write_info(seed_dir, info)
    log(f"[+] Prepared dependency seed {seed_dir}: id={seed_id[:12]} size={disk_bytes // 2**20} MiB, made {changed} entries readable")


@contextlib.contextmanager
def seed_lock(lib_dir: Path) -> Iterator[None]:
    """Serialize copies between containers that share the collection."""
    lock_path = lib_dir / LOCK_FILENAME
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"[*] Waiting for another container to finish copying dependencies into {lib_dir}...")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock_fd)


def lib_dir_state(lib_dir: Path, seed_info: dict) -> str:
    """Classify lib_dir as current, replaceable or foreign (never touched)."""
    if not lib_dir.exists():
        return "replaceable"
    if not lib_dir.is_dir():
        return "foreign"
    info = read_info(lib_dir)
    if info is not None and info.get("id") == seed_info["id"]:
        return "current"
    if info is not None or (lib_dir / COPYING_FILENAME).exists():
        return "replaceable"
    contents = [entry for entry in lib_dir.iterdir() if entry.name not in SEED_ONLY_FILENAMES]
    if not contents:
        return "replaceable"
    return "foreign"


@contextlib.contextmanager
def owner_writable(path: Path) -> Iterator[None]:
    """Let the owner write path for the duration, then restore its mode.

    Package managers install some trees read-only (pnpm's store, Go modules);
    their owner may still replace them after granting itself write access.
    """
    mode = stat.S_IMODE(path.lstat().st_mode)
    if mode & stat.S_IWUSR:
        yield
        return
    path.chmod(mode | stat.S_IWUSR)
    try:
        yield
    finally:
        path.chmod(mode)


def grant_owner_access(directory: Path) -> None:
    mode = stat.S_IMODE(directory.lstat().st_mode)
    if mode & stat.S_IRWXU != stat.S_IRWXU:
        directory.chmod(mode | stat.S_IRWXU)


def remove_tree(root: Path) -> None:
    """Remove a tree this UID owns, including directories installed read-only."""
    try:
        shutil.rmtree(root)
        return
    except PermissionError:
        pass
    grant_owner_access(root)
    for dirpath, dirnames, _filenames in os.walk(root):
        for name in dirnames:
            child = Path(dirpath) / name
            if not child.is_symlink():
                grant_owner_access(child)
    shutil.rmtree(root)


def clear_dir(lib_dir: Path) -> None:
    """Empty lib_dir in place, which also works when it is a mount point."""
    for entry in lib_dir.iterdir():
        if entry.name in (LOCK_FILENAME, COPYING_FILENAME):
            continue
        if entry.is_dir() and not entry.is_symlink():
            remove_tree(entry)
        else:
            entry.unlink()


def copy_seed(seed_dir: Path, lib_dir: Path) -> None:
    # cp -a keeps hard links, modes and timestamps, and clones extents where
    # the filesystem supports it. Run as the archivebox user, the copy belongs
    # to that user.
    copy_command = ["cp", "-a", "--", f"{seed_dir}/.", f"{lib_dir}/"]
    result = subprocess.run(copy_command, capture_output=True, text=True)
    if result.returncode != 0:
        details = result.stderr.strip().splitlines()[-5:]
        raise SeedError(f"copying {seed_dir} to {lib_dir} failed: " + " | ".join(details))
    for path in walk_entries(lib_dir):
        if path.name == CACHE_FILENAME and not path.is_symlink() and path.is_file():
            path.unlink()
    with contextlib.suppress(FileNotFoundError):
        (lib_dir / INFO_FILENAME).unlink()


def is_text_naming(path: Path, size: int, needle: bytes) -> bool:
    """Whether a file without NUL bytes contains needle, without reading it into memory."""
    if size == 0:
        return False
    with path.open("rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as content:
        # Executables and other binaries stop at their first NUL byte.
        if content.find(b"\0") != -1:
            return False
        return content.find(needle) != -1


def relocate(lib_dir: Path, seed_dir: Path) -> tuple[int, int]:
    """Point absolute seed paths in text files and symlinks at lib_dir.

    Binary files are left alone; the only ones that name the seed are .pyc
    files, whose recorded source path Python corrects when it imports them.
    """
    seed_text = str(seed_dir)
    lib_text = str(lib_dir)
    seed_bytes = seed_text.encode()
    seed_pattern = re.compile(re.escape(seed_bytes) + rb"(?![A-Za-z0-9_.-])")
    lib_bytes = lib_text.encode()
    rewritten_files = 0
    rewritten_links = 0
    for path in walk_entries(lib_dir):
        if is_seed_metadata(lib_dir, path):
            continue
        entry = path.lstat()
        if stat.S_ISLNK(entry.st_mode):
            target = os.readlink(path)
            if target == seed_text or target.startswith(seed_text + "/"):
                new_target = lib_text + target[len(seed_text) :]
                with owner_writable(path.parent):
                    path.unlink()
                    os.symlink(new_target, path)
                rewritten_links += 1
            continue
        if not stat.S_ISREG(entry.st_mode):
            continue
        if not is_text_naming(path, entry.st_size, seed_bytes):
            continue
        content = path.read_bytes()
        new_content = seed_pattern.sub(lambda _match: lib_bytes, content)
        with owner_writable(path), path.open("r+b") as file:
            file.write(new_content)
            file.truncate()
        rewritten_files += 1
    return rewritten_files, rewritten_links


def check_free_space(lib_dir: Path, needed_bytes: int) -> None:
    free_bytes = shutil.disk_usage(lib_dir).free
    if free_bytes < needed_bytes + FREE_SPACE_MARGIN_BYTES:
        raise SeedError(
            f"{lib_dir} has {free_bytes // 2**20} MiB free; copying the image's dependencies needs "
            f"{(needed_bytes + FREE_SPACE_MARGIN_BYTES) // 2**20} MiB",
        )


def is_within(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def unlink_stale_links(lib_dir: Path, seed_dir: Path) -> None:
    """Remove links on the way to lib_dir that lead into the seed or nowhere.

    Older images linked DATA_DIR/lib to the seed, and ``archivebox install``
    outside Docker links it to a host path that does not exist in the
    container. A link to another existing directory is the user's and is kept.
    """
    for path in [*reversed(lib_dir.parents), lib_dir]:
        if not path.is_symlink():
            continue
        target = path.resolve()
        if target.exists() and not is_within(target, seed_dir):
            continue
        log(f"[*] Replacing the link {path} -> {os.readlink(path)} with the collection's own directory")
        path.unlink()


FOREIGN_LIB_DIR_MESSAGE = (
    "{lib_dir} already contains files that were not copied from the image. "
    "Move them away (or set ABXPKG_LIB_DIR to another directory) and start again"
)


def replace_with_seed(seed_dir: Path, lib_dir: Path, seed_info: dict) -> None:
    lib_dir.mkdir(parents=True, exist_ok=True)
    with seed_lock(lib_dir):
        # Another container may have finished the copy while this one waited.
        state = lib_dir_state(lib_dir, seed_info)
        if state == "current":
            return
        if state == "foreign":
            raise SeedError(FOREIGN_LIB_DIR_MESSAGE.format(lib_dir=lib_dir))
        log(f"[*] Copying the image's preinstalled dependencies into {lib_dir} ({seed_info['bytes'] // 2**20} MiB)...")
        started = time.monotonic()
        (lib_dir / COPYING_FILENAME).touch()
        clear_dir(lib_dir)
        check_free_space(lib_dir, seed_info["bytes"])
        copy_seed(seed_dir, lib_dir)
        rewritten_files, rewritten_links = relocate(lib_dir, seed_dir)
        write_info(lib_dir, seed_info)
        (lib_dir / COPYING_FILENAME).unlink()
        elapsed = time.monotonic() - started
        log(f"[+] Copied dependencies into {lib_dir} in {elapsed:.1f}s (relocated {rewritten_files} files, {rewritten_links} links)")


def sync(seed_dir: Path, lib_dir: Path) -> None:
    seed_dir = seed_dir.resolve()
    seed_info = read_info(seed_dir)
    if seed_info is None:
        log(f"[!] {seed_dir} has no {INFO_FILENAME}; leaving {lib_dir} as it is")
        return
    lib_dir = lib_dir.absolute()
    unlink_stale_links(lib_dir, seed_dir)
    state = lib_dir_state(lib_dir, seed_info)
    if state == "current":
        return
    if state == "foreign":
        raise SeedError(FOREIGN_LIB_DIR_MESSAGE.format(lib_dir=lib_dir))
    try:
        replace_with_seed(seed_dir, lib_dir, seed_info)
    except PermissionError as error:
        raise LibDirNotWritableError(f"cannot replace {lib_dir} as uid {os.geteuid()}: {error}") from error


def main() -> int:
    parser = argparse.ArgumentParser(description="Keep a collection's ABXPKG_LIB_DIR in step with the image's preinstalled dependencies.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = subcommands.add_parser("prepare", help="record the seed's identity at image build time")
    prepare_parser.add_argument("seed_dir", type=Path)
    sync_parser = subcommands.add_parser("sync", help="copy the seed into the lib dir if it is missing or out of date")
    sync_parser.add_argument("seed_dir", type=Path)
    sync_parser.add_argument("lib_dir", type=Path)
    args = parser.parse_args()

    try:
        if args.command == "prepare":
            prepare(args.seed_dir)
        else:
            sync(args.seed_dir, args.lib_dir)
    except LibDirNotWritableError as error:
        log(f"[!] {error}")
        return EXIT_LIB_DIR_NOT_WRITABLE
    except (OSError, SeedError) as error:
        log(f"\n[X] Error: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
