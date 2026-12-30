__package__ = "archivebox.plugins"

import re
from mimetypes import guess_file_type
from contextlib import ExitStack, contextmanager
from html import escape
from html.parser import HTMLParser
from collections.abc import Iterable
from functools import lru_cache
from fnmatch import fnmatchcase
from importlib import import_module
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any, Protocol, TypedDict, cast

from abx_plugins import get_plugins_dir
from abx_dl.catalog import PluginCatalog, PluginConfigResolver
from django.utils.safestring import mark_safe

from archivebox.config.constants import CONSTANTS


class ConfigLookup(Protocol):
    def get(self, key: str, default: Any = None, /) -> Any: ...

    def items(self) -> Iterable[tuple[str, Any]]: ...


class PluginSpecialConfig(TypedDict):
    enabled: bool
    timeout: int
    binary: str


OPENCODE_PROVIDER_SETTINGS_PLUGIN = "opencode_providers"

BUILTIN_PLUGINS_DIR = Path(get_plugins_dir()).resolve()
USER_PLUGINS_DIR = CONSTANTS.USER_PLUGINS_DIR


def iter_plugin_dirs() -> list[Path]:
    """Return the exact plugin directories exposed by the shared catalog."""
    return [plugin.path for plugin in get_plugin_catalog().values()]


def _validate_presentation_metadata(name: str, manifest: dict[str, Any]) -> None:
    # Validate the declarations once, before requests select different subsets.
    # Otherwise one invalid plugin can silently disappear from cards but fail exports.
    string_fields = {"snapshot_output_group", "snapshot_live_preview_route"}
    for key, value in manifest.items():
        if key in string_fields:
            if not isinstance(value, str):
                raise ValueError(f"{name}: {key} must be a string")
        elif key in {"icon_hidden", "card_hidden", "card_interactive", "snapshot_files"} and type(value) is not bool:
            raise ValueError(f"{name}: {key} must be boolean")
        elif key in {"snapshot_output_order", "snapshot_stack_order"} and type(value) is not int:
            raise ValueError(f"{name}: {key} must be an integer")

    aliases = manifest.get("archive_result_aliases", [])
    if not isinstance(aliases, list) or any(not isinstance(value, str) or not value or value != value.strip() for value in aliases):
        raise ValueError(f"{name}: archive_result_aliases must contain nonempty names")
    if len(set(aliases)) != len(aliases):
        raise ValueError(f"{name}: archive_result_aliases contains duplicate names")

    inputs = manifest.get("inputs", [])
    if not isinstance(inputs, list) or not all(isinstance(pattern, str) and pattern for pattern in inputs):
        raise ValueError(f"{name}: inputs must contain file patterns")

    def relative_path(key, path):
        if (
            not isinstance(path, str)
            or not path
            or PurePosixPath(path).is_absolute()
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or "\\" in path
            or ":" in path
        ):
            raise ValueError(f"{name}: {key} has an invalid relative path: {path!r}")

    outputs = manifest.get("canonical_outputs", [])
    if not isinstance(outputs, list):
        raise ValueError(f"{name}: canonical_outputs must be a list")
    seen = set()
    for node in outputs:
        if (
            not isinstance(node, dict)
            or not isinstance(node.get("@type"), str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", node["@type"])
            or not isinstance(node.get("name"), str)
            or not re.fullmatch(r"[a-z][a-z0-9_]*", node["name"])
            or type(node.get("position")) is not int
            or node["position"] < 0
        ):
            raise ValueError(f"{name}: canonical_outputs requires @type, name and nonnegative integer position")
        if "contentUrl" in node:
            relative_path("canonical_outputs", node["contentUrl"])
        identity = node["name"], node["position"]
        if identity in seen:
            raise ValueError(f"{name}: canonical_outputs repeats {identity}")
        seen.add(identity)

    if "default_output_path" in manifest:
        path = manifest["default_output_path"]
        relative_path("default_output_path", path)

    for previewer, patterns in manifest.get("previewers", {}).items():
        if not isinstance(patterns, list) or not all(isinstance(item, str) and item for item in patterns):
            raise ValueError(f"{name}: previewers.{previewer} must contain file patterns")

    crawler_paths = manifest.get("crawler_output_paths", [])
    if not isinstance(crawler_paths, list):
        raise ValueError(f"{name}: crawler_output_paths must be a list")
    for path in crawler_paths:
        relative_path("crawler_output_paths", path)
        if any(char in path for char in "*?[]#$") or PurePosixPath(path).suffix not in {".html", ".htm"}:
            raise ValueError(f"{name}: crawler_output_paths requires exact HTML paths")

    extensions = manifest.get("output_extension_preference", [])
    if not isinstance(extensions, list) or any(
        not isinstance(group, list)
        or not group
        or any(not isinstance(extension, str) or not re.fullmatch(r"\.[\w.+-]+", extension) for extension in group)
        for group in extensions
    ):
        raise ValueError(f"{name}: output_extension_preference must contain lists of file extensions")

    for key in ("static_assets", "document_patterns"):
        groups = manifest.get(key, {})
        if not isinstance(groups, dict):
            raise ValueError(f"{name}: {key} must map formats to path lists")
        for format, paths in groups.items():
            if not isinstance(format, str) or not format or (key == "document_patterns" and not re.fullmatch(r"[\w.+-]+/[\w.+-]+", format)):
                raise ValueError(f"{name}: {key} has an invalid format: {format!r}")
            if not isinstance(paths, list) or not paths:
                raise ValueError(f"{name}: {key}.{format} must be a nonempty list")
            for path in paths:
                relative_path(key, path)
            if len(set(paths)) != len(paths):
                raise ValueError(f"{name}: {key}.{format} contains duplicate paths")


@lru_cache(maxsize=1)
def get_plugin_catalog() -> PluginCatalog:
    catalog = PluginCatalog.discover(extra_plugin_dirs=[USER_PLUGINS_DIR], runtime="archivebox")
    aliases = {}
    for plugin in catalog.values():
        _validate_presentation_metadata(plugin.name, plugin.manifest)
        for alias in plugin.manifest.get("archive_result_aliases", []):
            if alias in aliases or (alias in catalog and alias != plugin.name):
                raise ValueError(f"{plugin.name}: archive_result_aliases conflicts with another plugin: {alias}")
            aliases[alias] = plugin.name
    # Relative imports in Django apps must use the same roots as the catalog.
    import abx_plugins.plugins as packages

    roots = dict.fromkeys(str(p.path.parent) for p in catalog.values() if p.path.parent != BUILTIN_PLUGINS_DIR)
    packages.__path__[:] = [*reversed(roots), str(BUILTIN_PLUGINS_DIR)]
    return catalog


@lru_cache(maxsize=1)
def get_plugin_config_resolver() -> PluginConfigResolver:
    return PluginConfigResolver(get_plugin_catalog())


@lru_cache(maxsize=1)
def get_plugins() -> list[str]:
    """
    Get list of available plugins by discovering plugin directories.

    Returns plugin directory names for any plugin that exposes hooks, config.json,
    or a standardized templates/icon.html asset. This includes non-extractor
    plugins such as binary providers and shared base plugins.
    """
    return sorted(get_plugin_catalog())


def get_plugin_name(plugin: str) -> str:
    """
    Get the base plugin name without numeric prefix.

    Examples:
        '10_title' -> 'title'
        '26_readability' -> 'readability'
        '50_parse_html_urls' -> 'parse_html_urls'
    """
    parts = plugin.split("_", 1)
    if len(parts) == 2 and parts[0].isdigit():
        plugin = parts[1]
    return get_archive_result_aliases().get(plugin, plugin)


@lru_cache(maxsize=1)
def get_archive_result_aliases() -> dict[str, str]:
    return {alias: plugin.name for plugin in get_plugin_catalog().values() for alias in plugin.manifest.get("archive_result_aliases", [])}


def get_archive_result_names(plugin_name: str) -> tuple[str, ...]:
    """Return the canonical ArchiveResult name and its declared historic aliases."""
    canonical = get_plugin_name(plugin_name)
    aliases = get_archive_result_aliases()
    return tuple(dict.fromkeys((canonical, plugin_name, *(alias for alias, target in aliases.items() if target == canonical))))


def plugin_card_is_interactive(plugin_name: str) -> bool:
    plugin = get_plugin_catalog().get(get_plugin_name(plugin_name))
    return bool(plugin and plugin.manifest.get("card_interactive"))


def get_plugin_output_extension_preference(plugin_name: str) -> tuple[tuple[str, ...], ...] | None:
    plugin = get_plugin_catalog().get(get_plugin_name(plugin_name))
    groups = plugin.manifest.get("output_extension_preference") if plugin else None
    return tuple(tuple(extension.lower() for extension in group) for group in groups) if groups else None


def get_plugin_default_output_path(plugin_name: str) -> str | None:
    prefix, separator, base_name = plugin_name.partition("_")
    archive_result_name = base_name if separator and prefix.isdigit() else plugin_name
    plugin = get_plugin_catalog().get(get_plugin_name(plugin_name))
    path = plugin.manifest.get("default_output_path") if plugin else None
    return f"{archive_result_name}/{path}" if path else None


def get_screenshot_filenames(plugin_name: str, output_name: str | None = None) -> tuple[str, ...]:
    """Ask only a page image provider about legacy filenames and tiles."""
    if plugin_name not in get_snapshot_role_names("primary_preview"):
        return ()
    choose = getattr(plugin_module(get_plugin_name(plugin_name), "cards"), "get_screenshot_filenames", None)
    return choose(plugin_name, output_name) if choose else ()


def plugin_output_is_text(plugin_name: str) -> bool:
    plugin = get_plugin_catalog().get(get_plugin_name(plugin_name))
    return bool(plugin and plugin.manifest.get("output_str_type") == "text")


def read_plugin_output_text(plugin_name: str, snapshot_dir: Path, output_str: str = "") -> str:
    """Read a declared text value or the plugin's default saved artifact."""
    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    relative = get_plugin_default_output_path(plugin_name)
    if plugin_output_is_text(plugin_name) and output_str and (not relative or output_str not in {relative, Path(relative).name}):
        return output_str
    if relative:
        try:
            with resolve_contained_file(snapshot_dir, relative) as (path, _info):
                return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            pass
    return ""


@lru_cache(maxsize=32)
def get_snapshot_role_names(role: str) -> tuple[str, ...]:
    """Index JSON-LD output declarations before projecting a page of saved results."""
    providers = []
    for plugin in get_plugin_catalog().values():
        outputs = plugin.manifest.get("canonical_outputs", ())
        if role == "files":
            # File browser navigation is a UI choice, independent of whether
            # an extractor produced any saved files for a particular URL.
            enabled = plugin.manifest.get("snapshot_files")
            if enabled is None:
                enabled = not (
                    any(node["name"] == "html" for node in outputs)
                    or get_plugin_template(plugin.name, "full", fallback=False)
                    or plugin_has_custom_full_response(plugin.name)
                )
            if enabled:
                providers.append((0, plugin.name))
        elif role == "live_preview":
            if plugin.manifest.get("snapshot_live_preview_route"):
                providers.append((0, plugin.name))
        else:
            providers.extend((node["position"], plugin.name) for node in outputs if node["name"] == role)
    # Keep each producer's older ArchiveResult names directly after its own.
    return tuple(dict.fromkeys(name for _, plugin in sorted(providers) for name in get_archive_result_names(plugin)))


@lru_cache(maxsize=2)
def get_snapshot_thumbnail_image_names(*, screenshots_only: bool = False) -> tuple[str, ...]:
    """Admin grids need page images. Other surfaces also accept thumbnail cards."""
    if screenshots_only:
        return get_snapshot_role_names("primary_preview")
    return tuple(dict.fromkeys((*get_snapshot_role_names("primary_preview"), *get_snapshot_role_names("thumbnail"))))


@lru_cache(maxsize=256)
def _canonical_outputs(plugin: str, role: str):
    producer = get_plugin_catalog().get(get_plugin_name(plugin))
    return tuple(node for node in producer.manifest.get("canonical_outputs", ()) if node["name"] == role) if producer else ()


def get_snapshot_role_outputs(results, role: str):
    """Yield (result, saved path) by position, then producer, alias and result ID."""
    from archivebox.core.models import ArchiveResult

    names = get_snapshot_role_names(role)
    candidates = []
    for result in results:
        if result.plugin not in names:
            continue
        declared = _canonical_outputs(result.plugin, role)
        # Deferred fields must stay deferred on list pages. Only the hook's
        # own result can nominate files, never a graph extracted from the web.
        metadata = result.output_json if not isinstance(result, ArchiveResult) else result.__dict__.get("output_json")
        graph = metadata.get("@graph") if isinstance(metadata, dict) and metadata.get("@context") == "https://schema.org" else None
        nodes = []
        for node in graph if isinstance(graph, list) else ():
            if not isinstance(node, dict) or node.get("name") != role:
                continue
            if not any(node.get("@type") == shape["@type"] for shape in declared):
                continue
            if type(node.get("position")) is int and node["position"] >= 0 and isinstance(node.get("contentUrl"), str):
                nodes.append(node)
        # Older records and extension uploads have only output_str and the
        # manifest. Use the same producer priorities for those captures.
        for node in nodes or declared:
            key = (node["position"], names.index(result.plugin), str(result.id))
            candidates.append((key, result, node.get("contentUrl")))

    for _, result, url in sorted(candidates, key=lambda item: item[0]):
        if url is None:
            yield result, None
            continue
        if not url or ":" in url or "\\" in url or any(part in {"", ".", ".."} for part in url.split("/")):
            continue
        # A producer's pointer is only a preference within its recorded files.
        # Resolving it must never fetch a URL or probe the archive filesystem.
        try:
            path = ArchiveResult._resolve_output_file_path(result.plugin, url, result.output_file_map())
        except (TypeError, ValueError, OverflowError):
            continue
        if path:
            yield result, path


def get_snapshot_role_result(results, role: str):
    """Select the first successful result declared for a presentation role."""
    results_by_name = {result.plugin: result for result in results if result.status == "succeeded"}
    return next((results_by_name[name] for name in get_snapshot_role_names(role) if name in results_by_name), None)


def get_snapshot_canonical_html(snapshot, results):
    """Yield saved paths for the original URL and HTML export, in plugin preference order."""
    seen = set()
    successful = (r for r in results if r.status == "succeeded")
    for result, selected in get_snapshot_role_outputs(successful, "html"):
        name = result.plugin
        # Explicit nodes are already in order. Inserting output_str between
        # two of them could select an unrelated frame before the second file.
        if selected:
            if selected.lower().endswith((".html", ".htm", ".xhtml")) and selected not in seen:
                seen.add(selected)
                yield selected
            continue
        # Older captures may need the producer's index to identify the page.
        files = result.output_file_map()
        select = getattr(plugin_module(get_plugin_name(name), "documents"), "get_snapshot_canonical_html", None)
        output = (result.output_str or "").strip()
        if select:
            paths = select(snapshot_root=snapshot.output_dir.resolve(), url=snapshot.url, output_str=output, output_files=files)
        else:
            paths = (output, get_plugin_default_output_path(name))
        for path in paths:
            if not isinstance(path, str) or not path.lower().endswith((".html", ".htm", ".xhtml")):
                continue
            if files:
                path = result.output_file_path(path, files)
            elif "/" not in path:
                # Older captures only stored a filename in output_str.
                path = f"{name}/{path}"
            if not path or path in seen or "\\" in path or ".." in path.split("/") or PurePosixPath(path).is_absolute():
                continue
            if not files and not path.startswith(f"{name}/"):
                continue
            seen.add(path)
            yield path


def get_snapshot_role_paths(snapshot, results, role: str):
    """Yield distinct saved output paths in the declared role preference order."""
    successful = [result for result in results if result.status == "succeeded"]
    seen = set()
    for result, selected in get_snapshot_role_outputs(successful, role):
        path = selected or snapshot.plugin_output_path(result.plugin, archive_results=successful)
        if path and path not in seen:
            seen.add(path)
            yield path


@lru_cache(maxsize=1)
def get_previewers():
    """Index named previewers once. Multiple names can match the same file."""
    previewers = {}
    for owner, plugin in sorted(get_plugin_catalog().items(), key=lambda pair: pair[0] == "base"):
        declared = plugin.manifest.get("previewers", {})
        for name, patterns in declared.items():
            if name in previewers or name == "card" or not re.fullmatch("[a-z0-9_-]+", name):
                raise ValueError(f"{owner}: duplicate or invalid previewer name {name!r}")
            slot = f"previewers/{name}"
            if hasattr(plugin_module(owner, "previewers"), "render_file_preview"):
                slot = ""
            elif not get_plugin_template(owner, slot, fallback=False):
                slot = None
            previewers[name] = (owner, slot, tuple(pattern.lower() for pattern in patterns))
    return previewers


@lru_cache(maxsize=1)
def get_document_previewers():
    """Document modes also render offline and inside the sandboxed source viewer."""
    modes = {}
    for name, (owner, _, _) in get_previewers().items():
        declarations = getattr(plugin_module(owner, "previewers"), "DOCUMENT_PREVIEWERS", {})
        if name in declarations:
            modes[name] = declarations[name]
    return modes


@lru_cache(maxsize=4096)
def _matching_previewers(path, mime):
    filename = path.rsplit("/", 1)[-1]
    matches = {}
    for name, (owner, slot, patterns) in get_previewers().items():
        if any(
            pattern in (filename, mime, mime.partition("/")[0])
            or (pattern.startswith(".") and filename.endswith(pattern))
            or fnmatchcase(path, pattern)
            for pattern in patterns
        ):
            matches[name] = (owner, slot)
    return matches


def get_file_previewers(path: str, mimetype: str = "", *, root=None, read_prefix=None):
    """Resolve one file. Listings can query candidates without opening files."""
    mime = mimetype.partition(";")[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        mime = guess_file_type(path)[0] or ""
    candidates = _matching_previewers(path.lower(), mime)
    matches = {}

    @lru_cache(maxsize=1)
    def prefix():
        if read_prefix is not None:
            return read_prefix(4096)
        # Only the file-serving path invokes the prefix reader. Directory listings have neither source.
        assert root is not None
        from abx_plugins.plugins.base.filesystem import resolve_contained_file

        try:
            with resolve_contained_file(root, path) as (source, _), source.open("rb") as stream:
                return stream.read(4096)
        except (OSError, ValueError):
            return b""

    for name, (owner, slot) in candidates.items():
        # A document can use the native sandbox even when the producer
        # does not qualify for the plugin's richer preview template.
        if use_template := get_document_previewers().get(name):
            extractor = get_plugin_catalog().get(path.partition("/")[0])
            if not use_template(extractor.manifest if extractor else {}, mime):
                slot = None
        if slot is None and read_prefix is None:
            continue
        if read_prefix is not None or root is not None:
            check = getattr(plugin_module(owner, "previewers"), "matches_file", None)
            if check and not check(name, path=path, mimetype=mime, read_prefix=prefix):
                continue
        matches[name] = (owner, slot) if slot is not None else None
    return matches


def get_file_previewer(path: str, mimetype: str = "", *, root=None, view=None):
    matches = get_file_previewers(path, mimetype, root=root)
    if view:
        return matches.get(view)
    return next(iter(matches.values()), None)


def render_plugin_file_preview(provider: str, filename: str, output_url: str, *, static_base: str) -> str:
    """Render a registered file previewer independently of its extractor's primary output."""
    module = plugin_module(provider, "previewers")
    if module is None:
        raise ValueError(f"{provider}: Python previewers require previewers.py")
    return module.render_file_preview(filename, output_url, static_base=static_base)


def get_static_asset_bundle(format: str, provider: str | None = None) -> tuple[str, tuple[str, ...]]:
    """Select one provider's complete static asset bundle, with stable name ordering."""
    catalog = get_plugin_catalog()
    for name in [provider] if provider else sorted(catalog):
        plugin = catalog.get(name)
        if plugin is None:
            raise ValueError(f"Unknown static asset provider: {name}")
        bundles = plugin.manifest.get("static_assets", {})
        if format not in bundles:
            continue
        paths = bundles[format]
        return name, tuple(paths)
    raise ValueError(f"No plugin provides static assets for {format}")


def get_full_card_asset_providers():
    """Yield each plugin's path matcher and the assets it serves beside a matching snapshot."""
    for name, plugin in sorted(get_plugin_catalog().items()):
        matches = getattr(plugin_module(name, "cards"), "matches_full_card", None)
        if callable(matches):
            bundles = plugin.manifest.get("static_assets", {})
            # File-preview assets are shared at the export root. Replay workers
            # live beside the snapshot whose files they serve.
            paths = tuple(dict.fromkeys(path for kind, bundle in bundles.items() if kind != "file-preview" for path in bundle))
            yield name, matches, paths


def read_static_assets(config, provider: str, paths: tuple[str, ...]) -> dict[str, bytes]:
    """Read a provider's declared assets through its normal serving hook."""
    from django.http import HttpResponse

    assets = {}
    for path in paths:
        response = serve_plugin_static_asset(path, config, HttpResponse, provider=provider)
        if response is None:
            raise ValueError(f"Static asset provider {provider} cannot serve {path}")
        try:
            if response.status_code != 200:
                raise ValueError(f"Static asset provider {provider} returned {response.status_code} for {path}")
            assets[path] = b"".join(response.streaming_content) if response.streaming else response.content
        finally:
            response.close()
    return assets


@lru_cache(maxsize=4096)
def plugin_module_path(name: str, module: str) -> Path | None:
    """Find an optional host module without importing Django during config resolution."""
    plugin = get_plugin_catalog().get(name)
    if plugin is None:
        return None
    path = plugin.path.joinpath(*module.split("."))
    for source in (path.with_suffix(".py"), path / "__init__.py"):
        if source.is_file():
            return source
    return None


@lru_cache(maxsize=4096)
def plugin_module(name: str, module: str) -> ModuleType | None:
    path = plugin_module_path(name, module)
    if path is None:
        return None
    imported = import_module(f"abx_plugins.plugins.{name}.{module}")
    if not imported.__file__ or Path(imported.__file__).resolve() != path.resolve():
        raise ImportError(f"Plugin import does not match {path}")
    return imported


@lru_cache(maxsize=None)
def plugin_modules(module: str) -> dict[str, ModuleType]:
    return {name: item for name in get_plugin_catalog() if (item := plugin_module(name, module)) is not None}


def get_plugin_app(plugin_name: str) -> ModuleType | None:
    return plugin_module(get_plugin_name(plugin_name), "app")


def get_plugin_apps() -> dict[str, ModuleType]:
    return plugin_modules("app")


@lru_cache(maxsize=1)
def get_rule_plugins():
    # Index the original fixture IDs once. The editor also uses this mapping
    # after a rename, when the current name no longer identifies the plugin.
    return {pk: name for name, app in get_plugin_apps().items() for pk in getattr(app, "RULE_IDS", ())}


def register_plugin_eventbus(bus, config) -> None:
    """Offer each application plugin the bus; plugins own registration policy."""
    for app in get_plugin_apps().values():
        register = getattr(app, "register_eventbus", None)
        if register is not None:
            register(bus, config)


def current_process_attributes():
    """Project the registered Process identity without another database read."""
    from archivebox.machine.models import Process

    process = Process.current_readonly()
    if process is None:
        return {}
    return {
        "process.id": str(process.pk),
        "process.parent_id": str(process.parent_id or ""),
        "process.type": process.process_type,
        "worker.type": process.worker_type,
    }


@contextmanager
def plugin_operation(name, config, *, attributes=None):
    """Let application plugins observe bounded work outside an event bus."""
    # ExitStack preserves plugin cleanup on return, cancellation and failure;
    # the host never imports an optional monitoring SDK itself.
    with ExitStack() as stack:
        for app in get_plugin_apps().values():
            enter = getattr(app, "enter_operation", None)
            if enter is not None:
                stack.enter_context(enter(name, config, attributes=attributes or {}))
        yield


def get_subprocess_env(config):
    """Let enabled application plugins pass context to a child process."""
    env = {}
    for app in get_plugin_apps().values():
        prepare = getattr(app, "get_subprocess_env", None)
        if prepare is not None:
            env.update(prepare(config))
    return env


def wrap_plugin_asgi(application, config):
    """Compose optional application plugins around the complete ASGI lifetime."""
    for app in reversed(tuple(get_plugin_apps().values())):
        wrap = getattr(app, "wrap_asgi", None)
        if wrap is not None:
            application = wrap(application, config)
    return application


def get_snapshot_file_inventory(snapshot_dir: Path, *, verify: bool = False) -> dict[str, dict[str, Any]] | None:
    """Read the first available declared inventory without rescanning outputs."""
    seen = set()
    for name in get_snapshot_role_names("file_inventory"):
        name = get_plugin_name(name)
        if name in seen:
            continue
        seen.add(name)
        read = getattr(get_plugin_app(name), "read_snapshot_inventory", None)
        if read is None:
            raise ValueError(f"{name}: file inventory role requires read_snapshot_inventory")
        inventory = read(snapshot_dir, verify=verify)
        if inventory is not None:
            if not isinstance(inventory, dict):
                raise ValueError(f"{name}: read_snapshot_inventory must return a file metadata mapping or None")
            return inventory
    return None


def plugin_has_custom_full_response(plugin_name: str) -> bool:
    """Return whether a plugin renders its full template through a response hook."""
    module = plugin_module(plugin_name, "cards")
    return bool(module and getattr(module, "render_full_response", None))


@lru_cache(maxsize=1)
def get_card_inputs():
    """Index installed card templates that use another plugin's saved output."""
    return {
        name: tuple(plugin.manifest["inputs"])
        for name, plugin in get_plugin_catalog().items()
        if plugin.manifest.get("inputs") and get_plugin_template(name, "card", fallback=False)
    }


def matching_card_inputs(name, path, config):
    if path and getattr(config, f"{name.upper()}_ENABLED", True):
        return next((pattern for pattern in get_card_inputs().get(name, ()) if fnmatchcase(path, pattern)), None)
    return None


def serve_plugin_static_asset(path: str, config, response_class, *, provider: str | None = None):
    """Serve a selected provider's asset, or discover a live static asset handler."""
    modules = (plugin_module(provider, "staticfiles"),) if provider else plugin_modules("staticfiles").values()
    for module in modules:
        hook = getattr(module, "serve_static_asset_response", None)
        if hook is not None and (response := hook(path, config, response_class)) is not None:
            return response
    return None


@lru_cache(maxsize=1)
def get_installed_static_asset_provider():
    # Only the first ordinary static asset handler can make this promise
    # without running another provider's view during admission.
    for name in get_plugin_catalog():
        if callable(getattr(plugin_module(name, "staticfiles"), "serve_static_asset_response", None)):
            module = plugin_module(name, "staticfiles")
            return module if callable(getattr(module, "installed_static_asset", None)) else None
    return None


def prepare_installed_static_assets(plugins, config):
    from django.http import HttpResponse

    from archivebox.core.staticfiles import MAX_CACHED_ASSET_BYTES

    for name, plugin in plugins.items():
        if not plugin.manifest.get("static_assets"):
            continue
        module = plugin_module(name, "staticfiles")
        if prepare := getattr(module, "prepare_installed_static_assets", None):
            prepare(config, HttpResponse, max_asset_bytes=MAX_CACHED_ASSET_BYTES)


@lru_cache(maxsize=1)
def _named_document_providers():
    providers = []
    for name, plugin in sorted(get_plugin_catalog().items()):
        declarations = plugin.manifest.get("document_patterns", {})
        for content_type, patterns in declarations.items():
            module = plugin_module(name, "documents")
            hook = getattr(module, "rewrite_document", None)
            if not callable(hook):
                raise ValueError(f"{name}: document patterns require a rewrite_document hook")
            providers.append((name, content_type.lower(), tuple(patterns), hook))
    return tuple(providers)


def get_document_providers():
    """Load declared document transforms without importing them during catalog discovery."""
    return tuple((mime, patterns, hook) for _, mime, patterns, hook in _named_document_providers())


def _matching_document_hooks(rel_path: str, content_type: str):
    return (
        (name, hook)
        for name, mime, patterns, hook in _named_document_providers()
        if content_type == mime and any(fnmatchcase(rel_path, pattern) for pattern in patterns)
    )


def get_document_hooks(rel_path: str, content_type: str):
    """Select transforms without reading a captured document or its dependencies."""
    content_type = content_type.partition(";")[0].strip().lower()
    return tuple(hook for _, hook in _matching_document_hooks(rel_path, content_type))


def rewrite_saved_document(
    text: str,
    *,
    snapshot_root: Path,
    rel_path: str,
    content_type: str,
    page_url: str | None = None,
    document_url: str | None = None,
    source_text: str | None = None,
) -> tuple[str, int]:
    """Transform a served/exported document without modifying captured bytes."""
    from archivebox.storage.replay import recorded_replay_files

    content_type = content_type.partition(";")[0].strip().lower()
    count = 0
    # The existing slow-request stack sampler reads only this installed name
    # and whether provider resolution has completed, never the hook's inputs.
    _active_plugin = None

    matched = tuple(_matching_document_hooks(rel_path, content_type))
    for name, hook in matched:
        _active_plugin = name
        try:
            text, changed = hook(
                text,
                snapshot_root=snapshot_root,
                rel_path=rel_path,
                content_type=content_type,
                page_url=page_url,
                document_url=document_url,
                source_text=source_text,
                recorded_files=recorded_replay_files(snapshot_root),
            )
        finally:
            _active_plugin = None
        count += changed
    return text, count


def get_saved_page_roots(snapshot_root: Path, url: str, *, check_exists: bool = True):
    """Yield existing provider URL roots inside an authorized snapshot."""
    snapshot_root = Path(snapshot_root)
    contained_root = None
    seen = set()
    for module in plugin_modules("documents").values():
        hook = getattr(module, "saved_page_roots", None)
        if hook is None:
            continue
        paths = hook(snapshot_root, url)
        if not isinstance(paths, (tuple, list)):
            raise ValueError(f"{module.__name__}.saved_page_roots must return relative paths")
        for relative in paths:
            if (
                not isinstance(relative, str)
                or not relative
                or PurePosixPath(relative).is_absolute()
                or ".." in PurePosixPath(relative).parts
            ):
                raise ValueError(f"{module.__name__}: invalid saved page root: {relative!r}")
            root = snapshot_root / relative
            if root in seen:
                continue
            seen.add(root)
            if not check_exists:
                # File-serving callers validate the requested file itself. Checking
                # every provider directory first repeats remote metadata lookups.
                yield root
                continue
            try:
                # Missing providers are common on static asset fallbacks. One
                # stat proves absence without lstat-ing every ancestor first.
                if not root.is_dir():
                    continue
                if contained_root is None:
                    contained_root = snapshot_root.resolve()
                available = root.resolve().is_relative_to(contained_root)
            except (OSError, RuntimeError):
                continue
            if available:
                yield root


class _ReplayMetadataHead(HTMLParser):
    """Locate head metadata without parsing a potentially huge saved body."""

    def __init__(self, *, scriptless: bool):
        super().__init__()
        self.scriptless = scriptless
        self.offsets = [0]
        self.insertion = 0
        self.removals = []
        self.done = False

    def handle_decl(self, decl):
        if not self.done and decl.lower().startswith("doctype"):
            line, column = self.getpos()
            self.insertion = self.offsets[line - 1] + column + len(decl) + 3

    def handle_starttag(self, tag, attrs):
        if self.done and not (self.scriptless and tag == "link"):
            return
        line, column = self.getpos()
        start = self.offsets[line - 1] + column
        end = start + len(self.get_starttag_text() or "")
        if tag in {"html", "head"}:
            self.insertion = end
        elif tag not in {"base", "basefont", "bgsound", "link", "meta", "title", "noframes", "script", "style", "template", "noscript"}:
            # HTML permits omitted head/body tags. The first body element also
            # ends the head, so fragments need not scan their saved content.
            self.done = True
        values = dict(reversed(attrs))
        if not self.done and (
            (tag == "link" and {"canonical", "original"}.intersection((values.get("rel") or "").lower().split()))
            or (tag == "meta" and (values.get("name") or "").lower() == "robots")
        ):
            self.removals.append((start, end, ""))
        elif (
            self.scriptless
            and tag == "link"
            and "stylesheet" in (values.get("rel") or "").lower().split()
            and "crossorigin" in values
            and (values["crossorigin"] or "").lower() in {"", "anonymous"}
            and "integrity" not in values
        ):
            # A sandboxed document has an opaque origin even for its own saved
            # CSS. Use normal stylesheet loading under the snapshot's style-src
            # policy without granting CORS access to the archived files.
            from abx_plugins.plugins.base.html import Resources

            for attr in Resources.attribute.finditer(self.get_starttag_text() or ""):
                if attr[1].lower() == "crossorigin":
                    self.removals.append((start + attr.start(), start + attr.end(), ""))
                    break

    def handle_endtag(self, tag):
        if tag == "head":
            self.done = True


def add_document_metadata(document: str, original_url: str, *, scriptless: bool = False) -> str:
    """Set attribution on a rendered representation, never its saved source."""
    if not original_url:
        return document
    parsed = _ReplayMetadataHead(scriptless=scriptless)
    # Some sites emit stylesheet links beside the components that use them.
    # Only extend the existing parse through the last candidate, keeping
    # large pages without those links on the head-only fast path.
    through = 0
    if scriptless:
        for link in re.finditer(r"<link\s[^<>]*\bcrossorigin\b[^<>]*>", document, re.IGNORECASE):
            through = link.end()
    for offset in range(0, len(document), 4096):
        chunk = document[offset : offset + 4096]
        parsed.offsets.extend(offset + match.end() for match in re.finditer("\n", chunk))
        parsed.feed(chunk)
        if parsed.done and offset + len(chunk) >= through:
            break
    url = escape(original_url, quote=True)
    metadata = f'<link rel="canonical" href="{url}"><link rel="original" href="{url}"><meta name="robots" content="noindex, follow">'
    if len(parsed.removals) == 3 and document.startswith(metadata, parsed.insertion):
        # Full and thumbnail cards may also pass through shared response/export code.
        # Already-normalized metadata needs no second copy of the saved body.
        return document
    edits = [*parsed.removals, (parsed.insertion, parsed.insertion, metadata)]
    chunks = []
    previous = 0
    for start, end, replacement in sorted(edits):
        chunks.extend((document[previous:start], replacement))
        previous = end
    chunks.append(document[previous:])
    return "".join(chunks)


def render_plugin_full_response(path: str, output_url: str, *, provider: str | None = None, **kwargs):
    """Let plugin presentation hooks render a saved output's full template."""
    modules = (plugin_module(provider, "cards"),) if provider else plugin_modules("cards").values()
    for module in modules:
        render = getattr(module, "render_full_response", None)
        if render is not None and (response := render(path, output_url, **kwargs)) is not None:
            body, content_type, headers = response
            if content_type.partition(";")[0].strip().lower() == "text/html":
                body = add_document_metadata(body, kwargs.get("fallback_url", ""))
            return body, content_type, headers
    return None


def get_enabled_plugins(config: ConfigLookup | None = None, **config_kwargs: Any) -> list[str]:
    """
    Get the list of enabled plugins based on config and available hooks.

    Filters plugins by USE_/SAVE_ flags. Only returns plugins that are enabled.
    """
    if config is None:
        from archivebox.config.common import get_config

        config = get_config(**config_kwargs)

    return get_plugin_config_resolver().enabled_plugin_names_from_flat(dict(config.items()))


def get_search_backends():
    """Return plugins that declare both standalone search commands."""
    catalog = get_plugin_catalog()
    return {
        plugin.name.removeprefix("search_backend_"): plugin
        for plugin in sorted(catalog.values(), key=lambda plugin: (int(plugin.manifest.get("search_order", 1000)), plugin.name))
        if catalog.command(plugin.name, "search") is not None and catalog.command(plugin.name, "flush") is not None
    }


@lru_cache(maxsize=1)
def discover_plugin_configs() -> dict[str, dict[str, Any]]:
    """
    Discover all plugin config.json schemas.

    Each plugin can define a config.json file with JSONSchema defining
    its configuration options. This is intentionally cached because these
    schemas are plugin package metadata, not live user config; runtime values
    still come from env/db config at each callsite.
    """
    return get_plugin_config_resolver().schemas


def get_opencode_provider_keys() -> frozenset[str]:
    schema = discover_plugin_configs().get(OPENCODE_PROVIDER_SETTINGS_PLUGIN, {})
    return frozenset((schema.get("properties") or {}).keys())


def get_plugin_special_config(plugin_name: str, config: ConfigLookup, _visited: set[str] | None = None) -> PluginSpecialConfig:
    """
    Extract special config keys for a plugin following naming conventions.

    ArchiveBox recognizes 3 special config key patterns per plugin:
        - {PLUGIN}_ENABLED: Enable/disable toggle (default True)
        - {PLUGIN}_TIMEOUT: Plugin-specific timeout (fallback to TIMEOUT, default 300)
        - {PLUGIN}_BINARY: Primary binary path (default to plugin_name)
    """
    return cast(PluginSpecialConfig, get_plugin_config_resolver().runtime_settings(plugin_name, dict(config.items())))


DEFAULT_TEMPLATES = {
    "icon": """
        <span title="{{ plugin }}" style="display:inline-flex; width:20px; height:20px; align-items:center; justify-content:center;">
            {{ icon }}
        </span>
    """,
    "card": """
        <iframe src="{{ output_path }}" title="{{ display_name }} output"
                class="card-img-top"
                style="width: 100%; height: 100%; border: none;"
                sandbox="allow-same-origin allow-scripts allow-forms"
                loading="lazy"
                fetchpriority="low">
        </iframe>
    """,
    "full": """
        <iframe src="{{ output_path }}" title="{{ display_name }} output"
                class="full-page-iframe"
                style="width: 100%; height: 100vh; border: none;"
                sandbox="allow-same-origin allow-scripts allow-forms">
        </iframe>
    """,
}


@lru_cache(maxsize=1)
def get_snapshot_list_views() -> dict[str, dict[str, Any]]:
    """Register collection viewers by URL name against the authorized queryset."""
    modes = {}
    builtin = Path(__file__).parents[1] / "templates/snapshot_list"
    for path in builtin.glob("*/index.html"):
        folder = path.parent
        modes[folder.name] = {
            "plugin": None,
            "title": folder.name.title(),
            "icon": mark_safe((folder / "icon.svg").read_text().strip()),
            "query": "",
            "template": path,
        }
    for owner, module in plugin_modules("viewers").items():
        templates = get_plugin_catalog()[owner].path / "templates"
        icon = templates / "icon.html"
        for name, options in module.VIEWERS.items():
            if name in modes:
                raise ValueError(f"{owner}: duplicate viewer {name!r}")
            modes[name] = {
                "plugin": owner,
                "title": options.get("title", name.replace("_", " ").title()),
                "query": options.get("query", ""),
                "icon": mark_safe(icon.read_text().strip()) if icon.is_file() else "",
                "template": templates / "viewers" / f"{name}.html",
            }
    # Both switchers use the same order, followed by any collection-specific views.
    order = ("list", "grid", "vidgrid", "articlegrid", "musiclist", "podcastlist", "pdfgrid")
    return dict(sorted(modes.items(), key=lambda pair: (order.index(pair[0]) if pair[0] in order else len(order), pair[0])))


@lru_cache(maxsize=1)
def get_snapshot_file_views():
    """Each templates/snapshot_files/<name>/filetypes.txt selects files for the shared browser.

    Lines match a MIME type, its top-level type, or a snapshot-relative path
    glob. An optional layout.txt sets the initial layout. As in snapshot_list,
    the directory name is the URL key, independent of title.txt or the plugin.
    """
    views = {}
    builtin = Path(__file__).parents[1] / "templates/snapshot_files"
    folders = [path.parent for path in sorted(builtin.glob("*/filetypes.txt"))]
    folders.extend(folder for _, folder in template_directories("snapshot_files", "filetypes.txt"))
    for folder in folders:
        title = folder / "title.txt"
        layout = folder / "layout.txt"
        types = (folder / "filetypes.txt").read_text().lower().splitlines()
        if folder.name in views:
            raise ValueError(f"Duplicate snapshot_files entry: {folder}")
        views[folder.name] = {
            "title": title.read_text().strip() if title.is_file() else folder.name.replace("_", " ").title(),
            "layout": layout.read_text().strip() if layout.is_file() else "list",
            "filetypes": tuple(line.strip() for line in types if line.strip()),
        }
    return views


def template_directories(section, filename):
    """A directory identifies a view independently of its distribution package."""
    seen = {}
    for name, plugin in get_plugin_catalog().items():
        root = plugin.path / "templates" / section
        for path in sorted(root.glob(f"*/{filename}")):
            folder = path.parent
            if not path.is_file() or not path.resolve().is_relative_to(plugin.path.resolve()):
                raise ValueError(f"Invalid plugin template {path}")
            if not re.fullmatch("[a-z0-9_-]+", folder.name):
                raise ValueError(f"Invalid {section} name: {folder.name}")
            if folder.name in seen:
                raise ValueError(f"Duplicate {section} entry: {seen[folder.name]} and {folder}")
            seen[folder.name] = folder
            yield name, folder


@lru_cache(maxsize=2048)
def get_plugin_template(plugin: str, template_name: str, fallback: bool = True) -> str | None:
    """
    Get a plugin template by plugin name and template type.

    Args:
        plugin: Plugin name (e.g., 'screenshot', '15_singlefile')
        template_name: A template slot such as 'icon', 'card', or 'full'.
        fallback: If True, return default template if plugin template not found
    """
    base_name = get_plugin_name(plugin)

    catalog = get_plugin_catalog()
    if base_name in catalog:
        template_path = catalog.template_path(base_name, template_name)
        if template_path is not None:
            return template_path.read_text()

    if fallback:
        return DEFAULT_TEMPLATES.get(template_name, "")

    return None


@lru_cache(maxsize=512)
def get_plugin_icon(plugin: str) -> str:
    """
    Get the icon for a plugin from its icon.html template.
    """
    icon_template = get_plugin_template(plugin, "icon", fallback=False)
    if icon_template:
        return mark_safe(icon_template.strip())

    return mark_safe("📁")


# A list page repeats each plugin's icon on every row (~40 icons per snapshot),
# and inline SVG was about half of every row's HTML. Single-SVG icons are drawn
# once per page as <symbol>s (get_plugin_icon_sprite) and each row <use>s them.
# The <span> wrapper (classes, tooltip) and outer <svg> box stay per icon, and
# the symbol carries the drawing attributes, so the rendered icon is unchanged.
_ICON_SVG_RE = re.compile(r"(?:<!--.*?-->\s*)*(<span [^<>]*>)<svg ([^<>]*)>((?:(?!<svg\b|</svg>).)*)</svg></span>", re.S)
_ICON_SVG_ATTR_RE = re.compile(r'\s*([a-zA-Z][\w:-]*)="([^"<>]*)"')
_ICON_BOX_ATTRS = ("width", "height", "aria-hidden", "focusable")
_ICON_SYMBOL_ATTRS = frozenset(("viewBox", "preserveAspectRatio", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin"))
_ICON_NAMESPACES = {"xmlns": "http://www.w3.org/2000/svg", "xmlns:xlink": "http://www.w3.org/1999/xlink"}


@lru_cache(maxsize=512)
def get_plugin_icon_asset(plugin: str, *, wrapped: bool = True) -> tuple[str, bytes] | None:
    """Return a content-addressed standalone SVG for a plugin's list icon."""
    from hashlib import sha256

    if not re.fullmatch(r"[a-z0-9_]+", plugin) or plugin not in get_plugin_catalog():
        return None
    icon = str(get_plugin_icon(plugin))
    # List rows splice the drawing into its original wrapper. Standalone
    # images can also use icons supplied as just an SVG or with whitespace.
    match = _ICON_SVG_RE.fullmatch(icon) if wrapped else re.search(r"(<svg)\s+([^<>]*)>(.*)</svg\s*>", icon, re.S)
    if match is None:
        return None
    _, attributes, drawing = match.groups()
    if not re.search(r'\bxmlns="', attributes):
        attributes = f'xmlns="{_ICON_NAMESPACES["xmlns"]}" {attributes}'
    if "xlink:" in drawing and "xmlns:xlink=" not in attributes:
        attributes = f'xmlns:xlink="{_ICON_NAMESPACES["xmlns:xlink"]}" {attributes}'
    svg = f"<svg {attributes}>{drawing}</svg>".encode()
    return sha256(svg).hexdigest()[:20], svg


@lru_cache(maxsize=512)
def _plugin_icon_sprite_parts(plugin: str) -> tuple[str, str] | None:
    """(symbol, inline markup using it) for a single-SVG icon; None keeps the icon inline."""
    if not re.fullmatch(r"[a-z0-9_]+", plugin):
        return None
    match = _ICON_SVG_RE.fullmatch(str(get_plugin_icon(plugin)))
    if match is None:
        return None
    span, svg_attrs, drawing = match.groups()
    attrs = _ICON_SVG_ATTR_RE.findall(svg_attrs)
    # Anything besides the known box/drawing attributes (class, style, ids...)
    # might style the outer element differently; keep such icons inline.
    if "".join(f' {name}="{value}"' for name, value in attrs).strip() != svg_attrs.strip():
        return None
    # Namespace declarations describe the standalone SVG, not its appearance.
    # HTML's enclosing <svg> already supplies these namespaces for its symbols.
    if any(name not in _ICON_BOX_ATTRS and name not in _ICON_SYMBOL_ATTRS and _ICON_NAMESPACES.get(name) != value for name, value in attrs):
        return None
    # Branded gradients already namespace their IDs by plugin. They can live
    # in a shared symbol unchanged; arbitrary IDs could collide with other icons.
    drawing_ids = re.findall(r'\bid="([^"]+)"', drawing)
    if len(drawing_ids) != len(set(drawing_ids)) or any(not name.startswith(f"abx-{plugin}-") for name in drawing_ids):
        return None
    references = re.findall(r"url\(#([^\s)]+)\)", drawing)
    if drawing.count("url(") != len(references):
        return None
    references.extend(re.findall(r'\bhref="#([^"]+)"', drawing))
    if any(reference not in drawing_ids for reference in references):
        return None
    symbol_attrs = "".join(f' {name}="{value}"' for name, value in attrs if name in _ICON_SYMBOL_ATTRS)
    box_attrs = "".join(f' {name}="{value}"' for name, value in attrs if name in _ICON_BOX_ATTRS)
    symbol = f'<symbol id="abx-icon-{plugin}"{symbol_attrs}>{drawing}</symbol>'
    return symbol, f'{span}<svg{box_attrs}><use href="#abx-icon-{plugin}"></use></svg></span>'


def get_plugin_list_icon(plugin: str) -> str:
    """Icon markup for list rows; pages that use it must include get_plugin_icon_sprite()."""
    parts = _plugin_icon_sprite_parts(plugin)
    return mark_safe(parts[1]) if parts else get_plugin_icon(plugin)


def get_plugin_icon_sprite(plugins: Iterable[str] | None = None) -> str:
    """Hidden <svg> holding the requested plugin drawings (all plugins by default)."""
    names = get_plugin_catalog() if plugins is None else plugins
    symbols = "".join(parts[0] for name in sorted(set(names)) if (parts := _plugin_icon_sprite_parts(name)))
    if not symbols:
        return ""
    # Not display:none: some browsers then skip painting the referenced symbols.
    return mark_safe(f'<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">{symbols}</svg>')
