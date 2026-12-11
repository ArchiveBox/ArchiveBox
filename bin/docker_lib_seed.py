#!/usr/bin/env python3
"""Link a collection's ABXPKG_LIB_DIR to the image's preinstalled dependencies.

The Docker build installs every plugin dependency into ARCHIVEBOX_LIB_SEED_DIR
(/opt/archivebox/lib). At runtime ABXPKG_LIB_DIR is a directory inside the
collection, so the root filesystem can be read-only and anything installed
later stays with the collection. ``sync`` fills it with links into the seed
instead of a copy:

    <lib>/<provider>/                        real directory
    <lib>/<provider>/<container>/            real directory (packages, extensions, cache, bin)
    <lib>/<provider>/<container>/<entry>/    real directory (one package, extension or browser)
    everything below, and other files        symlink to the same path in the seed

abxpkg writes its ``derived.env`` caches into the real directories and installs
new packages beside the image's, while package files stay read-only in the image
at the paths they were installed at. ``derived.env`` files are neither linked
nor copied (abxpkg rebuilds them on first use), and neither is the seed's
top-level ``cache`` dir: package manager caches belong to the collection.

The entrypoint runs ``sync`` on every start. It creates what is missing, and
when a newer image drops a dependency it removes the links that no longer
resolve and the entry directories it made for them. Anything that is not a link
into the seed is left alone, and so is an entry directory holding anything
besides such links: a package installed at runtime, which keeps precedence over
the image's copy. Containers sharing a collection may start at the same time, so
every step tolerates another sync having done it first.

The links are read by whichever UID the container runs as, which is not the
seed's owner after a PUID remap. ``prepare`` runs once at build time and lets
every UID read the seed. ``sync`` stops with status 75 when a directory it
visits is not writable, e.g. one made under a previous PUID, so that the
entrypoint can run it again as root with ``--owner``.
"""

from __future__ import annotations

import argparse
import errno
import os
import stat
import sys
from pathlib import Path

CONTAINER_DIRS = frozenset({"packages", "extensions", "cache", "bin"})
CACHE_FILENAME = "derived.env"
# The lib dir belongs to another user; the entrypoint retries as root with --owner.
EXIT_NOT_OWNER = 75


def is_real_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def entries_of(path: Path) -> list[Path]:
    """List a directory that a concurrent sync may be removing."""
    try:
        return list(path.iterdir())
    except FileNotFoundError:
        return []


class Linker:
    def __init__(self, seed_dir: Path, owner: tuple[int, int] | None) -> None:
        self.seed_dir = seed_dir
        self.owner = owner

    def links_into_seed(self, path: Path) -> bool:
        try:
            target = os.readlink(path)
        except OSError:
            # Not a link, or removed meanwhile.
            return False
        return target == str(self.seed_dir) or target.startswith(f"{self.seed_dir}/")

    def claim(self, path: Path) -> None:
        """Hand what root creates or visits to the archivebox user, without following links."""
        if self.owner is not None:
            os.lchown(path, *self.owner)

    def make_dir(self, path: Path) -> None:
        if self.links_into_seed(path):
            path.unlink(missing_ok=True)
        path.mkdir(exist_ok=True)
        if self.owner is not None:
            self.claim(path)
        elif not os.access(path, os.W_OK | os.X_OK):
            # abxpkg could not write its caches or new packages here.
            raise PermissionError(errno.EACCES, "not writable", str(path))
        for entry in entries_of(path):
            if self.links_into_seed(entry) and not entry.exists():
                entry.unlink(missing_ok=True)

    def link(self, source: Path, path: Path) -> None:
        if source.name == CACHE_FILENAME or path.is_symlink() or path.exists():
            return
        try:
            path.symlink_to(source, target_is_directory=source.is_dir())
        except FileExistsError:
            return
        self.claim(path)

    def installed_at_runtime(self, path: Path) -> bool:
        if not is_real_dir(path):
            return False
        return any(entry.name != CACHE_FILENAME and not self.links_into_seed(entry) for entry in entries_of(path))

    def made_by_sync(self, path: Path) -> bool:
        entries = entries_of(path)
        links = [entry for entry in entries if self.links_into_seed(entry)]
        return bool(links) and all(entry in links or entry.name == CACHE_FILENAME for entry in entries)

    def remove_entry(self, path: Path) -> None:
        """Remove an entry dir sync made for a dependency the image no longer ships."""
        for entry in entries_of(path):
            entry.unlink(missing_ok=True)
        try:
            path.rmdir()
        except FileNotFoundError:
            return
        except OSError as error:
            # Something was installed into it meanwhile: it is no longer sync's to remove.
            if error.errno != errno.ENOTEMPTY:
                raise

    def sync_entry(self, source: Path, path: Path) -> None:
        if self.installed_at_runtime(path):
            return
        self.make_dir(path)
        for child in sorted(source.iterdir()):
            self.link(child, path / child.name)

    def sync_container(self, source: Path, path: Path) -> None:
        self.make_dir(path)
        for child in sorted(source.iterdir()):
            if is_real_dir(child):
                self.sync_entry(child, path / child.name)
            else:
                self.link(child, path / child.name)
        for entry in entries_of(path):
            if is_real_dir(entry) and not (source / entry.name).exists() and self.made_by_sync(entry):
                self.remove_entry(entry)

    def sync_provider(self, source: Path, path: Path) -> None:
        self.make_dir(path)
        for child in sorted(source.iterdir()):
            if is_real_dir(child) and child.name in CONTAINER_DIRS:
                self.sync_container(child, path / child.name)
            else:
                self.link(child, path / child.name)

    def sync(self, lib_dir: Path) -> None:
        unlink_links_into(lib_dir, self.seed_dir)
        for parent in reversed(lib_dir.parents):
            if parent.exists():
                continue
            try:
                parent.mkdir()
            except FileExistsError:
                continue
            self.claim(parent)
        self.make_dir(lib_dir)
        for child in sorted(self.seed_dir.iterdir()):
            path = lib_dir / child.name
            if child.name == "cache":
                self.make_dir(path)
            elif is_real_dir(child):
                self.sync_provider(child, path)
            else:
                self.link(child, path)


def unlink_links_into(lib_dir: Path, seed_dir: Path) -> None:
    """Replace links on the way to lib_dir that lead into the seed or nowhere.

    Older images linked DATA_DIR/lib to the seed, and ``archivebox install``
    outside Docker links it to a host path that does not exist in the
    container. A link to another existing directory is the user's and is kept.
    """
    for path in [*reversed(lib_dir.parents), lib_dir]:
        try:
            link_text = os.readlink(path)
        except OSError:
            continue
        target = path.resolve()
        if target.exists() and target != seed_dir and seed_dir not in target.parents:
            continue
        print(f"[*] Replacing the link {path} -> {link_text} with a directory", file=sys.stderr)
        path.unlink(missing_ok=True)


def make_readable_by_all(seed_dir: Path) -> int:
    """Add read permission for all, and search permission on directories.

    Only entries that lack it change, since changing an entry copies it into
    the new image layer. Execute bits on files are left as installed.
    """
    paths = [seed_dir]
    for root, dirnames, filenames in os.walk(seed_dir):
        paths.extend(Path(root) / name for name in [*dirnames, *filenames])
    changed = 0
    for path in paths:
        entry = path.lstat()
        if stat.S_ISLNK(entry.st_mode):
            continue
        mode = stat.S_IMODE(entry.st_mode)
        wanted = mode | stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
        if stat.S_ISDIR(entry.st_mode):
            wanted |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        if wanted == mode:
            continue
        path.chmod(wanted)
        changed += 1
    return changed


def parse_owner(value: str) -> tuple[int, int]:
    uid, _, gid = value.partition(":")
    return int(uid), int(gid)


def main() -> int:
    parser = argparse.ArgumentParser(description="Link a collection's ABXPKG_LIB_DIR to the image's preinstalled dependencies.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    sync_parser = subcommands.add_parser("sync", help="create the directories and links the lib dir is missing")
    sync_parser.add_argument("seed_dir", type=Path)
    sync_parser.add_argument("lib_dir", type=Path)
    sync_parser.add_argument("--owner", type=parse_owner, help="UID:GID to own what sync creates or visits, when run as root")
    prepare_parser = subcommands.add_parser("prepare", help="let every UID read the seed, once at build time")
    prepare_parser.add_argument("seed_dir", type=Path)
    args = parser.parse_args()

    seed_dir = args.seed_dir.resolve()
    if args.command == "prepare":
        changed = make_readable_by_all(seed_dir)
        print(f"[+] Made {changed} entries in {seed_dir} readable by every UID", file=sys.stderr)
        return 0
    lib_dir = args.lib_dir.absolute()
    if lib_dir == seed_dir or seed_dir in lib_dir.parents:
        return 0
    try:
        Linker(seed_dir, args.owner).sync(lib_dir)
    except PermissionError as error:
        print(f"[!] uid {os.geteuid()} cannot update {lib_dir}: {error}", file=sys.stderr)
        return EXIT_NOT_OWNER
    except OSError as error:
        print(f"\n[X] Error: linking {lib_dir} to the image's dependencies in {seed_dir} failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
