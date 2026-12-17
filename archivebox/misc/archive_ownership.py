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
