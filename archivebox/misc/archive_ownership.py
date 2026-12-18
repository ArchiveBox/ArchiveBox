"""Compare archive paths at the per-user directory boundary."""

import os
from pathlib import Path


def archive_path_owner(users_dir: Path, path: Path) -> str | None:
    """Identify a lexical owner; callers handling links must also check resolved paths."""
    normalized = Path(os.path.abspath(path))
    root = Path(os.path.abspath(users_dir))
    if not normalized.is_relative_to(root):
        return None
    parts = normalized.relative_to(root).parts
    return parts[0] if parts else None


def same_archive_owner(users_dir: Path, source: Path, target: Path) -> bool:
    owner = archive_path_owner(users_dir, source)
    return owner is not None and owner == archive_path_owner(users_dir, target)


def snapshot_location(path):
    """Identify the snapshot boundary in a current or timestamp-based collection layout."""
    import re
    import uuid

    from django.db.models import Q
    from archivebox.config.constants import CONSTANTS

    archive = CONSTANTS.ARCHIVE_DIR
    parts = path.relative_to(archive).parts
    if len(parts) >= 6 and parts[0] == "users" and parts[2] == "snapshots":
        return archive.joinpath(*parts[:6]), Q(pk=uuid.UUID(parts[5]))
    if parts and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", parts[0]):
        return archive / parts[0], Q(timestamp=parts[0])
    raise ValueError("outside a snapshot")
