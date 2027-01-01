#!/usr/bin/env python3

__package__ = "archivebox.cli"

import sys
import os
import json
import asyncio
import platform
import re
from pathlib import Path
from collections.abc import Iterable

import rich_click as click

from archivebox.misc.util import docstring, enforce_types


def _format_binary_abspath(
    abspath: str,
    *,
    pwd: Path,
    lib_dir: Path,
    personas_dir: Path,
    home: Path,
) -> str:
    # Display the selected launcher. Resolving its symlink can hide the
    # configured command behind a package's cli.js or a venv interpreter.
    normalized = Path(abspath).expanduser().absolute()

    candidate_bases: tuple[tuple[Path, str], ...] = (
        (pwd, "./"),
        (lib_dir, "ABXPKG_LIB_DIR/"),
        (personas_dir, "PERSONAS_DIR/"),
        (home, "~/"),
    )

    for base, prefix in candidate_bases:
        for candidate in (base, base.resolve(strict=False)):
            try:
                relative = normalized.relative_to(candidate)
            except ValueError:
                continue

            relative_str = relative.as_posix()
            if prefix == "./":
                return "." if not relative_str else f"./{relative_str}"
            if prefix == "ABXPKG_LIB_DIR/":
                return "ABXPKG_LIB_DIR" if not relative_str else f"ABXPKG_LIB_DIR/{relative_str}"
            if prefix == "PERSONAS_DIR/":
                return "PERSONAS_DIR" if not relative_str else f"PERSONAS_DIR/{relative_str}"
            return "~" if not relative_str else f"~/{relative_str}"

    return normalized.as_posix()


def _render_binary_abspath(abspath: str):
    from rich.text import Text

    if abspath.startswith("ABXPKG_LIB_DIR/"):
        return Text.assemble(("ABXPKG_LIB_DIR", "bright_blue"), (abspath.removeprefix("ABXPKG_LIB_DIR"), "green"))
    if abspath == "ABXPKG_LIB_DIR":
        return Text("ABXPKG_LIB_DIR", style="bright_blue")
    if abspath.startswith("PERSONAS_DIR/"):
        return Text.assemble(("PERSONAS_DIR", "medium_purple"), (abspath.removeprefix("PERSONAS_DIR"), "green"))
    if abspath == "PERSONAS_DIR":
        return Text("PERSONAS_DIR", style="medium_purple")
    if abspath.startswith("~/"):
        return Text.assemble(("~", "cyan"), (abspath.removeprefix("~"), "green"))
    if abspath == "~":
        return Text("~", style="cyan")
    if abspath.startswith("./"):
        return Text.assemble((".", "cyan"), (abspath.removeprefix("."), "green"))
    if abspath == ".":
        return Text(".", style="cyan")
    return Text(abspath, style="green")


def _binary_row_dedupe_key(
    *,
    display_name: str,
    valid: bool,
    version: str,
    provider: str,
    abspath: str,
) -> tuple[str, str, str, str]:
    if not valid:
        return (display_name, "", "", "")
    try:
        resolved_abspath = Path(abspath).expanduser().resolve(strict=False).as_posix()
    except Exception:
        resolved_abspath = abspath
    return (display_name, provider, version, resolved_abspath)


def _save_version_report(output, locations, config, plugins, binaries=(), requests=()):
    from abx_dl.config import CONFIG_FILE as plugin_config_file
    from abxpkg.config import _load_trusted_derived_cache
    from archivebox.config import CONSTANTS
    from archivebox.config.version import save_version_report
    from archivebox.misc.db import is_postgres

    # SQLite can change through its WAL without touching the main file.
    # A remote database has no corresponding local change marker.
    if is_postgres(config):
        return
    database = Path(config.DATABASE_NAME).resolve()
    locations.update((database, str(database) + "-wal", CONSTANTS.CONFIG_FILE, plugin_config_file, ".archivebox_id"))
    locations.update(
        (CONSTANTS.DATA_DIR, CONSTANTS.STATIC_DIR, CONSTANTS.ARCHIVE_DIR, CONSTANTS.PACKAGE_DIR / "__main__.py", sys.executable, __file__)
    )
    for plugin in plugins:
        locations.update((plugin.path.parent, plugin.path, plugin.path / "config.json"))

    # A previously missing command can appear on PATH. A managed package
    # can also change behind a stable launcher, so include the files abxpkg
    # fingerprinted when it validated the installation.
    if requests:
        lib = Path(config.ABXPKG_LIB_DIR)
        locations.update(os.get_exec_path())
        locations.update((lib / "bin", lib / "env" / "bin"))
        for binary in binaries:
            if binary and binary.abspath:
                locations.add(binary.abspath)
        for spec in requests:
            name = str(spec["name"])
            if os.path.isabs(name):
                locations.add(name)
        roots = set(lib.glob("*/"))
        roots.update(Path(v) for k, v in os.environ.items() if k.startswith("ABXPKG_") and k.endswith("_ROOT") and v)
        for root in roots:
            locations.update((root / "packages", root / "bin"))
            for path in (root / "derived.env", *root.glob("packages/*/derived.env")):
                locations.add(path)
                for entry in _load_trusted_derived_cache(str(path)).values():
                    if not isinstance(entry, dict) or not isinstance(fingerprints := entry.get("fingerprint"), list):
                        continue
                    for item in fingerprints:
                        if isinstance(item, dict) and isinstance(item.get("path"), str):
                            locations.add(item["path"])
    save_version_report("".join(output), locations)


@enforce_types
def version(
    quiet: bool = False,
    binaries: Iterable[str] = (),
    no_cache: bool = False,
) -> list[str]:
    """Print the ArchiveBox version, debug metadata, and installed dependency versions"""

    # fast path for just getting the version and exiting, dont do any slower imports
    from archivebox.config.version import VERSION

    print(VERSION)
    if quiet or "--version" in sys.argv:
        return []

    from rich.panel import Panel
    from rich.console import Console
    from abx_dl.tables import binary_dependency_status, binary_dependency_table

    from archivebox.config import CONSTANTS
    from archivebox.config.version import get_COMMIT_HASH, get_BUILD_TIME
    from archivebox.config.permissions import ARCHIVEBOX_USER, ARCHIVEBOX_GROUP, RUNNING_AS_UID, RUNNING_AS_GID, IN_DOCKER
    from archivebox.config.paths import get_data_locations, get_code_locations
    from archivebox.misc.checks import is_archivebox_source_root
    from archivebox.misc.logging_util import printable_folder_status
    from archivebox.config.common import get_config, normalize_runtime_config

    # Only the standalone, unfiltered diagnostic has a reusable report.
    # Explicit checks and embedded commands always go through the providers.
    record = sys.argv[1:] == ["version"] and not (binaries or no_cache)
    console = Console()
    locations: set[Path | str] = set()
    output = [VERSION + "\n"]

    def prnt(*args, **kwargs):
        # Capture the actual terminal rendering. Rich's export_text() applies
        # its own color system and can change ANSI output on narrow terminals.
        if not record:
            console.print(*args, **kwargs)
            return
        with console.capture() as capture:
            console.print(*args, **kwargs)
        rendered = capture.get()
        sys.stdout.write(rendered)
        output.append(rendered)

    # Check if LDAP is enabled (simple config lookup)
    config = get_config()
    LDAP_ENABLED = config.get("LDAP_ENABLED", False)

    p = platform.uname()
    COMMIT_HASH = get_COMMIT_HASH()
    prnt(
        f"[dark_green]ArchiveBox[/dark_green] [dark_goldenrod]v{CONSTANTS.VERSION}[/dark_goldenrod]",
        f"COMMIT_HASH={COMMIT_HASH[:7] if COMMIT_HASH else 'unknown'}",
        f"BUILD_TIME={get_BUILD_TIME()}",
    )
    prnt(
        f"IN_DOCKER={IN_DOCKER}",
        f"IN_QEMU={config.IN_QEMU}",
        f"ARCH={p.machine}",
        f"OS={p.system}",
        f"PLATFORM={platform.platform()}",
        f"PYTHON={sys.implementation.name.title()}" + (" (venv)" if CONSTANTS.IS_INSIDE_VENV else ""),
    )

    try:
        data_locations = get_data_locations(config=config)
        OUTPUT_IS_REMOTE_FS = data_locations.DATA_DIR.is_mount or data_locations.ARCHIVE_DIR.is_mount
    except Exception:
        OUTPUT_IS_REMOTE_FS = False

    try:
        DATA_DIR_STAT = CONSTANTS.DATA_DIR.stat()
        prnt(
            f"EUID={os.geteuid()}:{os.getegid()} UID={RUNNING_AS_UID}:{RUNNING_AS_GID} ARCHIVEBOX_USER={ARCHIVEBOX_USER}:{ARCHIVEBOX_GROUP}",
            f"FS_UID={DATA_DIR_STAT.st_uid}:{DATA_DIR_STAT.st_gid}",
            f"FS_PERMS={config.OUTPUT_PERMISSIONS}",
            f"FS_ATOMIC={config.ENFORCE_ATOMIC_WRITES}",
            f"FS_REMOTE={OUTPUT_IS_REMOTE_FS}",
        )
    except Exception:
        prnt(
            f"EUID={os.geteuid()}:{os.getegid()} UID={RUNNING_AS_UID}:{RUNNING_AS_GID} ARCHIVEBOX_USER={ARCHIVEBOX_USER}:{ARCHIVEBOX_GROUP}",
        )

    prnt(
        f"DEBUG={config.DEBUG}",
        f"IS_TTY={config.IS_TTY}",
        f"SUDO={CONSTANTS.IS_ROOT}",
        f"ID={CONSTANTS.MACHINE_ID}:{CONSTANTS.COLLECTION_ID}",
        f"SEARCH_BACKEND={config.SEARCH_BACKEND_ENGINE}",
        f"LDAP={LDAP_ENABLED}",
    )
    prnt()

    in_data_dir = (
        not is_archivebox_source_root(CONSTANTS.DATA_DIR)
        and os.access(CONSTANTS.ARCHIVE_DIR, os.R_OK)
        and os.access(CONSTANTS.CONFIG_FILE, os.R_OK)
    )
    if isinstance(binaries, str):
        requested_names = {name.strip() for name in binaries.split(",") if name.strip()}
    else:
        requested_names = {name for name in (binaries or ()) if name}

    if not in_data_dir:
        PANEL_TEXT = "\n".join(
            (
                "",
                "[violet]Hint:[/violet] [green]cd[/green] into a collection [blue]DATA_DIR[/blue] and run [green]archivebox version[/green] again...",
                "      [grey53]OR[/grey53] run [green]archivebox init[/green] to create a new collection in the current dir.",
                "",
                "      [i][grey53](this is [red]REQUIRED[/red] if you are opening a Github Issue to get help)[/grey53][/i]",
                "",
            ),
        )
        prnt(
            Panel(
                PANEL_TEXT,
                expand=False,
                border_style="grey53",
                title="[red]:exclamation: No collection [blue]DATA_DIR[/blue] is currently active[/red]",
                subtitle="Full version info is only available when inside a collection [light_slate_blue]DATA DIR[/light_slate_blue]",
            ),
        )
    prnt()

    from archivebox.plugins.discovery import get_enabled_plugins, get_plugin_catalog

    if not in_data_dir and not requested_names:
        prnt("[pale_green1][i] Binary Dependencies:[/pale_green1]")
        prnt("", "[grey53]Dependency checks require an initialized collection DATA_DIR.[/grey53]")
        prnt()
        prnt("[deep_sky_blue3][i] Code locations:[/deep_sky_blue3]")
        try:
            for name, path in get_code_locations(config=config).items():
                if isinstance(name, str) and isinstance(path, dict):
                    locations.add(path["path"])
                    prnt(printable_folder_status(name, path), overflow="ignore", crop=False)
        except Exception as e:
            record = False
            prnt(f"  [red]Error getting code locations: {e}[/red]")
        prnt()
        prnt("[red][i] Data locations:[/red] (not in a data directory)")
        prnt()
        if record:
            _save_version_report(output, locations, config, get_plugin_catalog().values())
        return []

    prnt("[pale_green1][i] Binary Dependencies:[/pale_green1]")
    failures = []
    seen_failures: set[str] = set()

    from archivebox.search.backends import get_available_backends
    from abx_dl.config import get_required_binary_requests
    from abx_dl.dependencies import resolve_binary_requests
    from abx_dl.orchestrator import create_bus
    from abxpkg.binary_service import BinaryEvent, BinaryService

    plugins = get_plugin_catalog()
    enabled_plugin_names = set(get_enabled_plugins(config=config))
    available_search_plugins = {plugin.name for plugin in get_available_backends(config).values()}
    runtime_config = normalize_runtime_config(dict(config.items()), json_safe=False)
    derived_config: dict[str, object] = {}
    if in_data_dir:
        try:
            from archivebox.config.django import setup_django

            setup_django()

            from archivebox.config.common import _environment_config
            from archivebox.machine.models import Machine
            from archivebox.services.machine_service import MachineService

            derived_config = MachineService.derived_config(Machine.current(), config, _environment_config())

        except Exception as e:
            prnt()
            record = False
            prnt("", f"[yellow]Warning: Could not query collection machine config; resolving through abxpkg: {e}[/yellow]")

    requested_lower = {name.lower() for name in requested_names}

    def binary_aliases(plugin, raw_name: str) -> set[str]:
        # A schema default and its setting still identify the same dependency
        # when a package manager supplies a differently named launcher.
        aliases = {raw_name.lower()}
        if match := re.fullmatch(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", raw_name):
            key = match.group(1)
            aliases.update((key.lower(), key.removesuffix("_BINARY").lower()))
            if default := plugin.config.properties.get(key, {}).get("default"):
                aliases.add(str(default).lower())
            if configured := runtime_config.get(key):
                aliases.update((str(configured).lower(), Path(str(configured)).name.lower()))
        return aliases

    declared_binary_specs: dict[str, dict[str, object]] = {}
    binary_records_by_plugin: dict[str, list[dict[str, object]]] = {}
    for plugin_name, plugin in plugins.items():
        plugin_requested = not requested_names or plugin_name.lower() in requested_lower
        requirements = plugin.config.required_binaries
        if not plugin_requested:
            requirements = [spec for spec in requirements if binary_aliases(plugin, str(spec.name)) & requested_lower]
            if not requirements:
                continue
        binary_records = get_required_binary_requests(
            plugin,
            requirements,
            overrides=runtime_config,
            derived_overrides=derived_config,
            run_output_dir=CONSTANTS.DATA_DIR,
        )
        # Render the exact requests resolved below. Rehydrating all schemas for
        # display doubled config work, and could describe different requests if
        # a config file changed while dependency resolution was running.
        binary_records_by_plugin[plugin_name] = binary_records
        for binary_record in binary_records:
            # Resolve through abxpkg, never the DB's last-known installation row.
            # Its cache validates current paths, permissions, package fingerprints
            # and runtime options. Forcing cold resolution here rehashed every
            # large binary and reran every version subprocess on each diagnostic,
            # even in an image that had already validated all of them at build.
            # Keep an explicit full recheck for diagnosing a suspect installation.
            binary_record["no_cache"] = no_cache
            signature = json.dumps(binary_record, sort_keys=True, default=str)
            declared_binary_specs.setdefault(signature, binary_record)

    loaded_binaries: dict[str, BinaryEvent | None] = {}
    if declared_binary_specs:
        binary_bus = create_bus(name="ArchiveBoxVersionBinaryCheck")
        BinaryService(binary_bus, auto_install=False, lib_dir=config.ABXPKG_LIB_DIR)

        async def resolve_declared_binaries() -> dict[str, BinaryEvent | None]:
            try:
                return await resolve_binary_requests(binary_bus, declared_binary_specs)
            finally:
                await binary_bus.wait_until_idle()
                await binary_bus.destroy(clear=False)

        loaded_binaries = asyncio.run(resolve_declared_binaries())

    rows_by_binary: dict[str, dict] = {}
    any_rows = False
    any_available = False
    compact_paths = console.is_terminal
    for plugin_name, plugin in plugins.items():
        if plugin_name not in binary_records_by_plugin:
            continue
        plugin_enabled = plugin_name in enabled_plugin_names
        disabled_by = ", ".join(
            f"{dependency.enabled_key}=False"
            for dependency in plugins.select([plugin_name]).values()
            if not config.get(dependency.enabled_key, True)
        )
        if plugin_enabled and plugin.config.search_scan and plugin_name not in available_search_plugins:
            # The scanner cannot run under this configuration; its binaries aren't required.
            plugin_enabled = False
            disabled_by = "search backend configuration"
        binary_records = binary_records_by_plugin[plugin_name]
        for binary_record in binary_records:
            display_name = Path(str(binary_record["name"])).name
            loaded = loaded_binaries[json.dumps(binary_record, sort_keys=True, default=str)]
            abspath = loaded.abspath if loaded is not None else ""
            version_str = str(loaded.version or "unknown") if loaded is not None else "unknown"
            provider = str(loaded.binprovider or "env") if loaded is not None else "env"
            valid = loaded is not None and Path(abspath).is_file()

            any_rows = True
            if valid:
                display_path = (
                    _format_binary_abspath(
                        abspath,
                        pwd=Path.cwd(),
                        lib_dir=config.ABXPKG_LIB_DIR,
                        personas_dir=CONSTANTS.PERSONAS_DIR,
                        home=Path.home(),
                    )
                    if compact_paths
                    else abspath
                )
                rendered_path = _render_binary_abspath(display_path) if compact_paths else display_path
                any_available = True
            else:
                rendered_path = "[grey53]not installed[/grey53]"
                if plugin_enabled and display_name not in seen_failures:
                    failures.append(display_name)
                    seen_failures.add(display_name)

            if not plugin_enabled:
                rendered_path = f"[grey53]disabled by {disabled_by or 'PLUGINS configuration'}[/grey53]"

            row = {
                "plugin": plugin_name,
                "status": binary_dependency_status(enabled=plugin_enabled, valid=valid),
                "binary": display_name,
                "version": version_str if valid else "-",
                "provider": provider if valid else "-",
                "path": rendered_path,
                "style": "" if plugin_enabled else "dim",
                "enabled": plugin_enabled,
                "valid": valid,
                "plugins": [plugin_name],
                "disabled_by": [disabled_by or "PLUGINS configuration"] if not plugin_enabled else [],
            }
            existing = rows_by_binary.get(display_name)
            if existing is None:
                rows_by_binary[display_name] = row
            else:
                consumers = list(dict.fromkeys([*existing["plugins"], plugin_name]))
                disabled_reasons = list(dict.fromkeys([*existing["disabled_by"], *row["disabled_by"]]))
                # Disabled consumers cannot mask an active requirement. If any
                # active request fails (e.g. a version floor), keep that failure.
                if plugin_enabled and (not existing["enabled"] or not valid):
                    existing.update(row)
                existing["plugins"] = consumers
                existing["disabled_by"] = disabled_reasons
                existing["plugin"] = ", ".join(consumers)
                if not existing["enabled"]:
                    existing["path"] = f"[grey53]disabled by {', '.join(disabled_reasons)}[/grey53]"

    rows = list(rows_by_binary.values())

    if console.is_terminal and console.width < 120:
        from rich.text import Text

        for row in rows:
            heading = Text.from_markup(str(row["status"]))
            heading.append(f" {row['binary']} {row['version']} ({row['provider']}) · {row['plugin']}")
            prnt(heading, style=str(row["style"]))
            path = row["path"]
            prnt(Text.assemble("   ", path if isinstance(path, Text) else Text.from_markup(str(path))), style=str(row["style"]))
    else:
        table = binary_dependency_table(rows)
        table.expand = False
        table.title = None
        table.box = None
        for column in table.columns:
            column.width = None
            column.max_width = None
            column.ratio = None
        prnt(table)

    if not any_rows:
        prnt("", "[grey53]No required binaries declared for discovered plugins.[/grey53]")
    elif not any_available:
        prnt("", "[grey53]No binaries detected. Run [green]archivebox install[/green] to detect dependencies.[/grey53]")

    if not requested_names:
        # Show code and data locations
        prnt()
        prnt("[deep_sky_blue3][i] Code locations:[/deep_sky_blue3]")
        try:
            for name, path in get_code_locations(config=config).items():
                if isinstance(name, str) and isinstance(path, dict):
                    locations.add(path["path"])
                    prnt(printable_folder_status(name, path), overflow="ignore", crop=False)
        except Exception as e:
            record = False
            prnt(f"  [red]Error getting code locations: {e}[/red]")

        prnt()
        if os.access(CONSTANTS.ARCHIVE_DIR, os.R_OK) or os.access(CONSTANTS.CONFIG_FILE, os.R_OK):
            prnt("[bright_yellow][i] Data locations:[/bright_yellow]")
            try:
                for name, path in get_data_locations(config=config).items():
                    if isinstance(name, str) and isinstance(path, dict):
                        locations.add(path["path"])
                        prnt(printable_folder_status(name, path), overflow="ignore", crop=False)
            except Exception as e:
                record = False
                prnt(f"  [red]Error getting data locations: {e}[/red]")

            try:
                from archivebox.misc.checks import check_data_dir_permissions

                check_data_dir_permissions()
            except Exception:
                pass
        else:
            prnt()
            prnt("[red][i] Data locations:[/red] (not in a data directory)")

    prnt()

    if failures:
        prnt("[red]Error:[/red] [yellow]Failed to detect the following binaries:[/yellow]")
        prnt(f"      [red]{', '.join(failures)}[/red]")
        prnt()
        prnt("[violet]Hint:[/violet] To install missing binaries automatically, run:")
        prnt("      [green]archivebox install[/green]")
        prnt()
    if record:
        _save_version_report(output, locations, config, plugins.values(), loaded_binaries.values(), declared_binary_specs.values())
    return failures


@click.command()
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    help="Only print ArchiveBox version number and nothing else. (equivalent to archivebox --version)",
)
@click.option(
    "--no-cache",
    is_flag=True,
    help="Reprobe binary versions and hashes instead of reusing validated provider caches.",
)
@click.option(
    "--binaries",
    "-b",
    help="Select binaries to detect DEFAULT=curl,wget,git,yt-dlp,chrome,single-file,readability-extractor,postlight-parser,... (all)",
)
@docstring(version.__doc__)
def main(**kwargs):
    version(**kwargs)


if __name__ == "__main__":
    main()
