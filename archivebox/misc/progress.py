"""Report collection layout and suppress worker chatter during interactive maintenance."""

import logging
import sys
from contextlib import ExitStack, contextmanager, suppress

# Existing migrations import the row reporter from this path.
from django_migration_live_progress.progress import (
    current_progress,
    migration_progress as report_progress,
    migration_rows as migration_rows,
)


@contextmanager
def migration_progress(*args, **kwargs):
    with report_progress(*args, **kwargs) as progress, ExitStack() as stack:

        def show_log(record):
            return (
                current_progress.get() is not progress
                or record.levelno >= logging.WARNING
                or not record.name.startswith("archivebox.workers.")
            )

        # RichHandler uses a separate console. Keep per-snapshot logs in the file
        # without breaking the live counter in the foreground terminal.
        if progress.live and sys.stderr.isatty() and (handler := logging.getHandlerByName("default")):
            handler.addFilter(show_log)
            stack.callback(handler.removeFilter, show_log)
        yield progress


def observe_layout(source, version):
    """Save only versions encountered by an existing scan, never a file list."""
    progress = current_progress.get()
    if not progress or not version:
        return
    # Store layout versions only on reports that scan ArchiveBox storage.
    seen = vars(progress).setdefault("layouts", {}).setdefault(source, set())
    if version not in seen:
        from django.core.cache import caches

        seen.add(version)
        # Status is disposable and must never decide whether to move a file.
        with suppress(OSError, ValueError):
            ordered = sorted(seen, key=lambda item: tuple(map(int, item.split("."))))
            caches["progress"].set(f"layout:{source}", "–".join(dict.fromkeys((ordered[0], ordered[-1]))), timeout=None)


def track(iterable, label, total=None, unit="snapshots"):
    with migration_progress(label, total, unit) as progress:
        for item in iterable:
            yield item
            progress.done += 1
