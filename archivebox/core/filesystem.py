"""Snapshot layout rules shared by the runner, storage worker and archivebox update."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from django_compact_uuid import compact_uuid
from django_filesystem_migrations import Filesystem, Migration
from django_filesystem_migrations.files import MigrationError, move_tree

from archivebox.config import CONSTANTS

if TYPE_CHECKING:
    from .models import Snapshot


TIMESTAMP_VERSION = r"^0\.[0-7]\.\d+$"


def normalize(version: str) -> str:
    # Patch releases shared the same flat timestamp layout.
    return "0.7.0" if re.fullmatch(TIMESTAMP_VERSION, version) else version


def snapshot_path(snapshot: Snapshot, version: str) -> Path:
    if normalize(version) in ("0.7.0", "0.8.0", "0.8.5"):
        return CONSTANTS.ARCHIVE_DIR / snapshot.timestamp

    date = snapshot.bookmarked_at or snapshot.created_at
    day = date.strftime("%Y%m%d") if date else "unknown"
    domain = snapshot.extract_domain_from_url(snapshot.url)
    # Imports can carry a hyphenated str or UUID until reloaded. The path must
    # stay the same when the ORM materializes a compact UUID on the next read.
    return CONSTANTS.USERS_DIR / snapshot.created_by.username / CONSTANTS.SNAPSHOTS_DIR_NAME / day / domain / compact_uuid(snapshot.id).hex


def move_snapshot(snapshot: Snapshot, source: Path, destination: Path) -> tuple[Path, Path] | None:
    moved = move_tree(source, destination, preserve=snapshot._preserve_migration_metadata, preserved=preserved_index)
    if moved or source == destination or destination.exists():
        snapshot.convert_index_json_to_jsonl(output_dir=destination)
    return moved


def preserved_index(source: Path, destination: Path) -> Path | None:
    if source.name in ("index.json", "index.jsonl"):
        from .models import Snapshot

        return Snapshot._migration_metadata_path(source, destination)
    return None


def migrate_crawl(snapshot: Snapshot, source: Path, destination: Path) -> tuple[Path, Path] | None:
    moved = move_snapshot(snapshot, source, destination)
    snapshot.crawl.migrate_legacy_output_dir()
    return moved


def hyphenated_path(snapshot: Snapshot) -> Path:
    return snapshot_path(snapshot, "0.9.5").with_name(str(UUID(str(snapshot.id))))


def compact_snapshot(snapshot: Snapshot, source: Path, destination: Path) -> tuple[Path, Path] | None:
    # Most 0.9.4 directories are canonical. Only probe the old spelling once,
    # without walking the tree or opening an index on a slow mount.
    moved = move_snapshot(snapshot, source, destination) if source.is_dir() else None
    snapshot.crawl.migrate_legacy_output_dir()
    return moved


def cleanup(snapshot: Snapshot, moved: list[tuple[Path, Path]]) -> None:
    for old_dir, new_dir in moved:
        if not snapshot._cleanup_old_migration_dir(old_dir, new_dir):
            raise MigrationError(f"Could not clean up verified migration directory: {old_dir}")


def finish(snapshot: Snapshot, original: str, source_dir: Path | None, moved: list[tuple[Path, Path]]) -> None:
    directory = snapshot_path(snapshot, snapshot.fs_version)
    if original == "0.9.4" and snapshot.fs_version == "0.9.5" and source_dir is None:
        cleanup(snapshot, moved)
        snapshot.hydrate_archiveresult_output_metadata(snapshot_dir=directory)
        return
    if directory.exists():
        snapshot.reconcile_with_index(output_dir=directory, update_existing_archive_results=False)
        snapshot.hydrate_archiveresult_output_metadata(snapshot_dir=directory)
    cleanup(snapshot, moved)


# These conversions can merge existing trees and rewrite metadata. There is
# no unambiguous inverse for the source contents of a historical snapshot.
filesystem: Filesystem[Snapshot] = Filesystem(
    path=snapshot_path,
    normalize=normalize,
    modified_field="modified_at",
    help_text='Filesystem version of this snapshot (e.g., "0.7.0", "0.8.0", "0.9.4").',
    migrations=[
        # Timestamp directories mixed every user's captures in one folder.
        # Group by owner, date and domain, with the snapshot UUID as identity.
        Migration(
            ("0.7.0", "0.8.0", "0.8.5"),
            "0.9.0",
            move_snapshot,
        ),
        # Early nested layouts could leave both the snapshot and its crawl
        # under older names. Start from the directory still serving the files
        # and expose the crawl at its canonical path without copying siblings.
        Migration(
            ("0.9.0", "0.9.1", "0.9.2", "0.9.3"),
            "0.9.4",
            migrate_crawl,
            source_path=lambda row: row.output_dir,
        ),
        # Some imports already marked 0.9.4 used hyphenated UUIDs. Give those
        # rows another pass so lookups by compact UUID find the saved files.
        Migration(
            "0.9.4",
            "0.9.5",
            compact_snapshot,
            source_path=hyphenated_path,
        ),
    ],
    finish=finish,
)
