from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from abxbus import EventBus

if TYPE_CHECKING:
    from abx_dl.catalog import PluginCatalog
    from abx_dl.cli import ProgressConsole
    from archivebox.config.common import ArchiveBoxBaseConfig

from .archive_result_service import ArchiveResultService
from .binary_service import ArchiveBoxBinaryService
from .crawl_service import CrawlService
from .machine_service import MachineService
from .process_service import ProcessService
from .snapshot_service import SnapshotService
from .tag_service import TagService

__all__ = [
    "bus_name",
    "count_selected_hooks",
    "create_bus",
    "progress_console",
    "register_services",
    "ArchiveResultService",
    "ArchiveBoxBinaryService",
    "CrawlService",
    "MachineService",
    "ProcessService",
    "SnapshotService",
    "TagService",
]


def bus_name(prefix: str, identifier: str) -> str:
    normalized = "".join(ch if ch.isalnum() else "_" for ch in identifier)
    return f"{prefix}_{normalized}"


def create_bus(*, config: ArchiveBoxBaseConfig | dict[str, Any] | None = None, **kwargs: Any) -> EventBus:
    """Create an ArchiveBox bus and register apps with resolved operation config.

    CrawlRunner defers registration until its asynchronous startup has resolved
    crawl state. Passing None creates that bus without registering apps yet.
    """
    from abx_dl.orchestrator import create_bus as create_abx_dl_bus
    from archivebox.plugins.discovery import register_plugin_eventbus
    from archivebox.config.common import normalize_runtime_config

    bus = create_abx_dl_bus(**kwargs)
    if config is not None:
        register_plugin_eventbus(bus, normalize_runtime_config(config))
    return bus


def count_selected_hooks(catalog: PluginCatalog, selected_plugins: list[str] | None) -> int:
    selected = catalog.select(selected_plugins) if selected_plugins is not None else catalog
    return sum(1 for plugin in selected.values() for hook in plugin.hooks if "CrawlSetup" in hook.name or "Snapshot" in hook.name)


def register_services(
    bus: EventBus,
    *,
    results: ArchiveResultService | None = None,
    crawl: bool = False,
    lib_dir: Path | None = None,
) -> tuple[ProcessService, ArchiveBoxBinaryService, MachineService]:
    from abxpkg.binary_service import BinaryService

    # Register persistence before resolution so even a cached response
    # has a matching process when its completion event is delivered.
    processes = ProcessService(bus, on_started=results.started if results else None)
    binaries = ArchiveBoxBinaryService(bus, crawl=crawl)
    BinaryService(bus, lib_dir=lib_dir, auto_install=False)
    TagService(bus)
    return processes, binaries, MachineService(bus)


def progress_console(stream: TextIO, interactive_tty: bool) -> ProgressConsole:
    from abx_dl.cli import ProgressConsole

    try:
        terminal_size = os.get_terminal_size(stream.fileno())
        terminal_width = terminal_size.columns
        terminal_height = terminal_size.lines
    except (AttributeError, OSError, ValueError):
        terminal_size = shutil.get_terminal_size(fallback=(160, 40))
        terminal_width = terminal_size.columns
        terminal_height = terminal_size.lines
    return ProgressConsole(
        file=stream,
        force_terminal=interactive_tty,
        width=terminal_width,
        height=terminal_height,
        _environ={
            "COLUMNS": str(terminal_width),
            "LINES": str(terminal_height),
        },
    )
