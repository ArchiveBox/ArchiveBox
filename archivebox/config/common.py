from __future__ import annotations

__package__ = "archivebox.config"

import copy
import inspect
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import timedelta
from functools import cache, lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, urlparse

import archivebox
from archivebox.plugins.selection import AllCapturePluginsDisabledError, format_plugin_selection, parse_plugin_selection

if TYPE_CHECKING:
    from .configset import COMPUTED_CONFIG_KEYS as COMPUTED_CONFIG_KEYS
    from .configset import RUNTIME_REPORTING_CONFIG_KEYS as RUNTIME_REPORTING_CONFIG_KEYS
    from .schema import PLUGIN_CONFIG_SCHEMAS as PLUGIN_CONFIG_SCHEMAS
    from .schema import SYSTEM_PLUGIN_NAMES as SYSTEM_PLUGIN_NAMES
    from .schema import AllauthConfig as AllauthConfig
    from .schema import ArchiveBoxBaseConfig as ArchiveBoxBaseConfig
    from .schema import ArchiveBoxConfig as ArchiveBoxConfig
    from .schema import ArchivingConfig as ArchivingConfig
    from .schema import BaseConfigSet as BaseConfigSet
    from .schema import DatabaseConfig as DatabaseConfig
    from .schema import GeneralConfig as GeneralConfig
    from .schema import LDAPConfig as LDAPConfig
    from .schema import SearchBackendConfig as SearchBackendConfig
    from .schema import ServerConfig as ServerConfig
    from .schema import ShellConfig as ShellConfig
    from .schema import StorageConfig as StorageConfig

    # The lazy settings subclass below inherits all fields from ArchiveBoxConfig.
    class ArchiveBoxSourceSettings(ArchiveBoxConfig): ...


ConfigOverrides = Mapping[str, object]
ConfigPayload = dict[str, object]
PluginSchemaDocuments = dict[str, dict[str, Any]]
LIVE_CONFIG_BASE_URL = "/admin/environment/config/"


def _is_cookie_file_config_key(key: str) -> bool:
    return key in {"COOKIES_FILE", "AUTH_STORAGE_FILE"} or key.endswith("_COOKIES_FILE")


def _resolve_cookie_file_paths(config: dict[str, Any]) -> dict[str, Any]:
    """Keep collection-relative auth paths valid after hooks change cwd."""
    from .constants import CONSTANTS

    for key, value in config.items():
        if _is_cookie_file_config_key(key):
            if value is None or (isinstance(value, str) and not value.strip()):
                config[key] = ""
                continue
            file_path = Path(value).expanduser()
            if not file_path.is_absolute():
                file_path = CONSTANTS.DATA_DIR / file_path
            config[key] = str(file_path.absolute())
    return config


###################### Config ##########################

_WARNED_ARCHIVING_CONFIGS: set[tuple[int, bool]] = set()
_WARNED_CONFIG_TYPOS: set[str] = set()


def _legacy_bool(value: object) -> bool | None:
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def permissions_from_legacy_public_flags(raw_config: Mapping[str, object]) -> str | None:
    if str(raw_config.get("PERMISSIONS") or "").strip():
        return None

    public_snapshots = _legacy_bool(raw_config.get("PUBLIC_SNAPSHOTS"))
    public_index = _legacy_bool(raw_config.get("PUBLIC_INDEX"))
    if public_snapshots is False:
        return "private"
    if public_index is False:
        return "unlisted"
    if public_snapshots is True or public_index is True:
        return "public"
    return None


def base_url_from_legacy_server_config(raw_config: Mapping[str, object]) -> str:
    """Derive the current canonical URL from the pre-0.9 server settings."""

    def normalize(value: object) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""

    for key in ("ARCHIVE_BASE_URL", "ADMIN_BASE_URL"):
        candidate = normalize(raw_config.get(key))
        if candidate:
            return candidate

    listen_host = str(raw_config.get("LISTEN_HOST") or "").strip()
    if listen_host and listen_host.lower() not in {"archivebox.localhost:8000", "archivebox.localhost:5797"}:
        return normalize(listen_host)

    csrf_origins = [normalize(origin) for origin in str(raw_config.get("CSRF_TRUSTED_ORIGINS") or "").split(",")]
    csrf_origins = [origin for origin in csrf_origins if origin]
    nondefault_csrf_origins = [
        origin
        for origin in csrf_origins
        if origin not in {"http://admin.archivebox.localhost:8000", "http://admin.archivebox.localhost:5797"}
    ]
    if len(nondefault_csrf_origins) == 1:
        return nondefault_csrf_origins[0]

    allowed_hosts = [host.strip() for host in str(raw_config.get("ALLOWED_HOSTS") or "").split(",") if host.strip() != "*"]
    if len(allowed_hosts) == 1:
        return normalize(allowed_hosts[0])

    if len(csrf_origins) == 1:
        return csrf_origins[0]
    return normalize(listen_host)


def resolve_delete_after_config_value(*configs: Mapping[str, Any] | None) -> str:
    for config in configs:
        if config is None:
            continue
        value = config.get("DELETE_AFTER")
        # Explicit JSON zero/false disables retention instead of inheriting it.
        if value is not None and value != "":
            return str(value)
    return "0"


_SENSITIVE_CONFIG_KEY_NEEDLES = ("TOKEN", "SECRET", "API_KEY", "APIKEY", "PASSWORD")
SENSITIVE_CONFIG_VALUE_REDACTED = "********"
_SCOPE_CRAWL_FROZEN = "crawl_frozen"
_SCOPE_CRAWL_EXECUTION = "crawl_execution"
_SCOPE_SERVER = "server"
_MACHINE_ONLY_CORE_KEYS = frozenset({"BASE_URL", "DEBUG", "USE_COLOR", "SHOW_PROGRESS", "SEARCH_BACKEND_ENGINE"})
# These Base plugin fields describe the worker's shared toolchain and paths,
# even though hooks need the current values in their execution environment.
_MACHINE_ONLY_PLUGIN_RUNTIME_KEYS = frozenset(
    {"TMP_DIR", "ABXPKG_LIB_DIR", "PATH", "NODE_MODULES_DIR", "NODE_MODULE_DIR", "NODE_PATH", "NODE_V8_COVERAGE"},
)


@cache
def plugin_execution_maps():
    """App plugins can share execution settings between Machines and Personas."""
    from .schema import PLUGIN_CONFIG_SCHEMAS, SYSTEM_PLUGIN_NAMES

    return {
        key: prop
        for name in SYSTEM_PLUGIN_NAMES
        for key, prop in PLUGIN_CONFIG_SCHEMAS.get(name, {}).get("properties", {}).items()
        if prop.get("type") == "object" and prop.get("x-scope") == _SCOPE_CRAWL_EXECUTION
    }


@cache
def machine_only_config_keys() -> frozenset[str]:
    """Machine owns service settings, not shared capture dependencies."""
    from .schema import PLUGIN_CONFIG_SCHEMAS, SYSTEM_PLUGIN_NAMES

    owned = _plugin_config_properties({name: schema for name, schema in PLUGIN_CONFIG_SCHEMAS.items() if name in SYSTEM_PLUGIN_NAMES})
    shared = _plugin_config_properties({name: schema for name, schema in PLUGIN_CONFIG_SCHEMAS.items() if name not in SYSTEM_PLUGIN_NAMES})
    return (
        _MACHINE_ONLY_CORE_KEYS
        | _MACHINE_ONLY_PLUGIN_RUNTIME_KEYS
        | frozenset(
            input_name
            for key in owned.keys() - shared.keys() - plugin_execution_maps().keys()
            for input_name in (key, *(owned[key].get("x-aliases") or ()))
        )
    )


@cache
def host_config_keys() -> frozenset[str]:
    from .configset import RUNTIME_REPORTING_CONFIG_KEYS

    return machine_only_config_keys() | RUNTIME_REPORTING_CONFIG_KEYS


@lru_cache(maxsize=1)
def _plugin_sensitive_config_keys() -> frozenset[str]:
    from .schema import PLUGIN_CONFIG_SCHEMAS

    # Any plugin may mark a shared setting sensitive. Flattening a second
    # time here would also discard all but the last declaration of the key.
    return frozenset(
        str(key)
        for schema in PLUGIN_CONFIG_SCHEMAS.values()
        for key, prop in schema.get("properties", {}).items()
        if isinstance(prop, Mapping) and prop.get("x-sensitive")
    )


def is_sensitive_config_key(key: str) -> bool:
    """True if a config key names a credential and must be write-only in the UI.

    Matches any key whose uppercase form contains ``TOKEN``, ``SECRET``,
    ``API_KEY``, ``APIKEY``, or ``PASSWORD`` — covers ``SECRET_KEY``,
    ``OPENAI_API_KEY``, ``TWOCAPTCHA_APIKEY``, ``GITHUB_TOKEN``,
    ``ADMIN_PASSWORD``, etc. Centralized here so the KeyValueWidget
    (Machine/Crawl/Snapshot/Persona admin forms), the plugin config grid,
    REST API responses, and any future surface that round-trips raw config
    values all agree on which keys to redact.
    """
    key = str(key or "")
    upper = key.upper()
    return (
        upper == "SOCIALACCOUNT_PROVIDERS"
        or key in _plugin_sensitive_config_keys()
        or any(needle in upper for needle in _SENSITIVE_CONFIG_KEY_NEEDLES)
    )


def redact_sensitive_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of ``config`` with credential values replaced by ``********``.

    Used wherever a config dict crosses an API/export/debug-dump boundary. The
    widget-side write-only treatment handles the form-render path; this helper
    handles every JSON-response path (REST schemas, ``to_json`` exports, admin
    debug views, etc.). Empty values are passed through unchanged so callers
    can still tell "unset" from "set-but-hidden."
    """
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        return {}
    redacted: dict[str, Any] = {}
    for key, value in config.items():
        if is_sensitive_config_key(str(key)) and value not in (None, ""):
            redacted[key] = SENSITIVE_CONFIG_VALUE_REDACTED
        else:
            redacted[key] = value
    return redacted


def _normalize_legacy_archivedotorg_config(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """Resolve the historical Wayback spelling within one config source."""
    if "SAVE_ARCHIVE_DOT_ORG" not in config:
        return config
    normalized = dict(config)
    value = normalized.pop("SAVE_ARCHIVE_DOT_ORG")
    normalized.setdefault("ARCHIVEDOTORG_ENABLED", value)
    return normalized


def normalize_runtime_config(
    config: archivebox.config.common.BaseConfigSet | Mapping[str, Any] | str | None,
    *,
    only_crawl_execution: bool = False,
    exclude_runtime_derived: bool = False,
    exclude_crawl_execution: bool = False,
    exclude_keys: frozenset[str] = frozenset(),
    json_safe: bool = True,
) -> dict[str, Any]:
    """Return config filtered for runtime/frozen usage, optionally JSON-safe."""
    from .configset import BaseConfigSet
    from .schema import ArchiveBoxConfig

    if config is None:
        return {}
    if isinstance(config, BaseConfigSet):
        config = config.model_dump(mode="json")
    elif isinstance(config, str):
        config = json.loads(config)
        if not isinstance(config, dict):
            raise ValueError("Expected a JSON object for config")
    else:
        config = dict(config)

    config = _normalize_legacy_archivedotorg_config(config)
    runtime_derived_keys = ArchiveBoxConfig.runtime_derived_config_keys() if exclude_runtime_derived else frozenset()
    filtered = {
        key: value
        for key, value in config.items()
        if (
            value is not None
            and (not exclude_keys or str(key).upper() not in exclude_keys)
            and (not only_crawl_execution or ArchiveBoxConfig.scope_for_key(str(key)) == _SCOPE_CRAWL_EXECUTION)
            and (not exclude_runtime_derived or str(key) not in runtime_derived_keys)
            and (not exclude_crawl_execution or ArchiveBoxConfig.scope_for_key(str(key)) != _SCOPE_CRAWL_EXECUTION)
        )
    }
    if not json_safe:
        return filtered
    return {key: value for key, value in json.loads(json.dumps(filtered, default=str)).items() if value is not None}


def build_crawl_config_snapshot(
    *,
    persona: Any = None,
    overrides: Mapping[str, Any] | None = None,
    base_config: archivebox.config.common.ArchiveBoxBaseConfig | Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Build the frozen crawl config stored on Crawl.config at creation time."""
    from archivebox.misc.db import uses_crawl_claims
    from .schema import PLUGIN_CONFIG_SCHEMAS, SYSTEM_PLUGIN_NAMES, ArchiveBoxBaseConfig, _BOOL_ADAPTER

    crawl_overrides = normalize_runtime_config(overrides, exclude_keys=host_config_keys())
    if parse_plugin_selection(crawl_overrides.get("PLUGINS")) is None:
        # An empty selection must not shadow a nonempty Machine or Persona default.
        crawl_overrides.pop("PLUGINS", None)
    explicit_overrides = set(crawl_overrides)
    plugin_owned_keys = set(_plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)) - set(ArchiveBoxBaseConfig.model_fields)
    # A different node may execute this crawl. Keep the saved preferences
    # intact so removing a Compose override restores them on the next run.
    # Visibility is persisted at creation. A crawl without a persona must
    # still inherit a private collection default from the submitting node.
    if base_config is None and persona is None and "PERMISSIONS" not in crawl_overrides:
        if permissions := _environment_config().get("PERMISSIONS"):
            crawl_overrides["PERMISSIONS"] = permissions
    effective = get_config(persona=persona, base_config=base_config, overrides=crawl_overrides, include_env=False)
    frozen = effective.for_crawl_frozen()

    # The worker derives enable flags from PLUGINS. Fold explicit capture overrides
    # into that selection before dropping execution-only fields, so each scheduled
    # dispatch starts from today's defaults without freezing binaries or credentials.
    explicit_flags = _explicit_plugin_enabled_keys(crawl_overrides)
    flags = {key: name for name, key in _plugin_enabled_config_keys().items() if key in explicit_flags and name not in SYSTEM_PLUGIN_NAMES}
    if flags:
        from archivebox.plugins.discovery import get_enabled_plugins, get_plugin_catalog

        names = parse_plugin_selection(effective.PLUGINS)
        if names is None:
            names = [name for name in get_enabled_plugins(config=effective) if name not in SYSTEM_PLUGIN_NAMES]
        disabled = set()
        inputs = dict(_plugin_enabled_input_names())
        for key, name in flags.items():
            source = key if key in crawl_overrides else next(k for k in crawl_overrides if k in inputs[key])
            if not _BOOL_ADAPTER.validate_python(crawl_overrides[source]):
                disabled.add(name)
            elif name not in names:
                names.append(name)
        # An empty selector means inherit defaults, which would undo an opt-out.
        selected = get_plugin_catalog().select(names, disabled_names=disabled)
        roots = [name for name in names if name in selected]
        if not roots:
            raise AllCapturePluginsDisabledError("Plugin overrides disabled every selected capture plugin.")
        frozen["PLUGINS"] = format_plugin_selection(roots)
    # Persona-owned plugin values stay live unless the crawl explicitly overrides them.
    persona_config = persona.get_derived_config() if persona is not None else {}
    for key in plugin_owned_keys - explicit_overrides:
        if key in persona_config:
            frozen.pop(key, None)

    # The accepting node may never run the crawl. Capacity and extra
    # browser flags (e.g. a local Vulkan driver) belong to the capturing
    # machine unless the crawl or persona explicitly chose them.
    if uses_crawl_claims():
        for key in ("CRAWL_MAX_CONCURRENT_SNAPSHOTS", "CHROME_ARGS_EXTRA"):
            if key not in explicit_overrides and key not in persona_config:
                frozen.pop(key, None)
    return frozen


@cache
def _config_console(stderr: bool):
    # Config is also loaded by silent workers. Construct each output stream
    # only when a config diagnostic actually needs formatting.
    from rich.console import Console

    return Console(stderr=stderr)


def rprint(*args, file=None, **kwargs):
    _config_console(file is sys.stderr).print(*args, **kwargs)


# Configuration derived from native controls rather than edited as a raw value.
UI_MANAGED_CONFIG_KEYS = frozenset({"PLUGINS"})


def parse_delete_after(value) -> timedelta | None:
    if value is None:
        return None

    raw = str(value).strip().lower()
    if raw in ("", "0", "none", "false", "no", "off"):
        return None

    match = re.fullmatch(r"(\d+)\s*(h|hr|hrs|hour|hours|d|day|days|w|week|weeks|mo|month|months|y|yr|yrs|year|years)", raw)
    if not match:
        raise ValueError("DELETE_AFTER must be 0 or a duration like 1h, 7d, 4w, 6mo, or 1y.")

    amount = int(match.group(1))
    unit = match.group(2)
    if amount <= 0:
        return None
    if unit in ("h", "hr", "hrs", "hour", "hours"):
        duration = timedelta(hours=amount)
    elif unit in ("d", "day", "days"):
        duration = timedelta(days=amount)
    elif unit in ("w", "week", "weeks"):
        duration = timedelta(weeks=amount)
    elif unit in ("mo", "month", "months"):
        duration = timedelta(days=30 * amount)
    else:
        duration = timedelta(days=365 * amount)

    if duration < timedelta(hours=1):
        raise ValueError("DELETE_AFTER must be 0 or at least 1h.")
    return duration


def _plugin_user_config_value(value: Any) -> str:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (dict, list, bool, int, float)) or value is None:
        return json.dumps(value)
    return str(value)


def _plugin_user_config(config: Mapping[str, object]) -> dict[str, str]:
    return {key: _plugin_user_config_value(value) for key, value in config.items()}


@cache
def _plugin_config_input_names() -> frozenset[str]:
    from .schema import PLUGIN_CONFIG_SCHEMAS

    names: set[str] = set()
    for schema in PLUGIN_CONFIG_SCHEMAS.values():
        for key, prop in (schema.get("properties") or {}).items():
            names.add(key)
            names.update(str(alias) for alias in prop.get("x-aliases", []))
            if fallback := prop.get("x-fallback"):
                names.add(str(fallback))
    return frozenset(names)


def _plugin_input_config(config: Mapping[str, object]) -> dict[str, object]:
    """Return explicit inputs read by plugin fields, aliases, and fallbacks."""
    input_names = _plugin_config_input_names()
    return {str(key): value for key, value in _normalize_legacy_archivedotorg_config(config).items() if str(key) in input_names}


def _explicit_plugin_enabled_keys(config: Mapping[str, object]) -> set[str]:
    """Return canonical ``*_ENABLED`` keys explicitly provided by the user.

    ``PLUGINS`` is a selector, not an override for concrete plugin enable flags.
    If a user passes ``PLUGINS=wget`` and ``SAVE_WGET=False`` together, the
    alias-resolved ``WGET_ENABLED=False`` must survive the model validator that
    expands ``PLUGINS`` into concrete booleans.
    """
    provided = {str(key) for key in _normalize_legacy_archivedotorg_config(config)}
    return {key for key, input_names in _plugin_enabled_input_names() if provided & input_names}


@lru_cache(maxsize=1)
def _plugin_enabled_input_names() -> tuple[tuple[str, frozenset[str]], ...]:
    """Each plugin ``*_ENABLED`` key with the input names (key and aliases) that set it.

    Derived only from the plugin schemas loaded at import; get_config() checks
    several inputs against it per call, so re-walking every schema was waste.
    """
    from .schema import PLUGIN_CONFIG_SCHEMAS

    enabled_inputs: list[tuple[str, frozenset[str]]] = []
    for key, prop in _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS).items():
        if not key.endswith("_ENABLED") or not isinstance(prop, Mapping):
            continue
        aliases = prop.get("x-aliases")
        input_names = {key, *(str(alias) for alias in aliases if str(alias).strip())} if isinstance(aliases, list) else {key}
        enabled_inputs.append((key, frozenset(input_names)))
    return tuple(enabled_inputs)


def _plugin_config_properties(plugin_schemas: PluginSchemaDocuments) -> dict[str, dict[str, Any]]:
    properties: dict[str, dict[str, Any]] = {}
    for schema in plugin_schemas.values():
        schema_properties = schema.get("properties") or {}
        if isinstance(schema_properties, dict):
            properties.update(schema_properties)
    return properties


@lru_cache(maxsize=1)
def _archivebox_config_input_names() -> set[str]:
    from .schema import PLUGIN_CONFIG_SCHEMAS, ArchiveBoxConfig

    names = set(ArchiveBoxConfig.model_fields)
    for field in ArchiveBoxConfig.model_fields.values():
        if isinstance(field.alias, str):
            names.add(field.alias)
    for prop in _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS).values():
        aliases = prop.get("x-aliases") if isinstance(prop, Mapping) else None
        if isinstance(aliases, list):
            names.update(str(alias) for alias in aliases if str(alias).strip())
    return names


def filter_crawl_env(env: Mapping[str, Any]) -> dict[str, Any]:
    """Project known config inputs for hooks; preserve tool env and plugin credentials."""
    from .schema import ArchiveBoxConfig

    allowed = (ArchiveBoxConfig._crawl_runtime_keys() | host_config_keys()) - {"PLUGINS", "SEARCH_BACKEND_ENGINE"}
    inputs = _archivebox_config_input_names()
    return {key: value for key, value in env.items() if not key.startswith("ARCHIVEBOX_STORAGE_") and (key not in inputs or key in allowed)}


def __getattr__(name: str):
    if name in {"RUNTIME_REPORTING_CONFIG_KEYS", "COMPUTED_CONFIG_KEYS", "IniConfigSettingsSource", "decode_config_inputs"}:
        from . import configset

        return getattr(configset, name)
    if name == "CONSTANTS":
        from .constants import CONSTANTS

        return CONSTANTS
    if name in {
        "AllauthConfig",
        "ArchiveBoxBaseConfig",
        "ArchiveBoxConfig",
        "ArchivingConfig",
        "BaseConfigSet",
        "DatabaseConfig",
        "GeneralConfig",
        "LDAPConfig",
        "PLUGIN_CONFIG_SCHEMAS",
        "SYSTEM_PLUGIN_NAMES",
        "SearchBackendConfig",
        "ServerConfig",
        "ShellConfig",
        "StorageConfig",
    }:
        from . import schema

        return getattr(schema, name)
    if name != "ArchiveBoxSourceSettings":
        raise AttributeError(name)
    # Keep the directly constructible BaseSettings API, but normal config reads
    # only need ArchiveBoxConfig's fields and source options. Building another
    # subclass copies every core/plugin field into an otherwise unused model.
    from pydantic import create_model
    from pydantic_settings import BaseSettings, SettingsConfigDict

    from .schema import ArchiveBoxConfig

    model = create_model(
        name,
        __base__=(ArchiveBoxConfig, BaseSettings),
        __config__=SettingsConfigDict(**{**ArchiveBoxConfig.model_config, "extra": "ignore"}),
        __module__=__name__,
        __doc__="Environment and INI source loader for the pure runtime config model.",
    )
    globals()[name] = model
    return model


_ENV_SOURCE_VALUES: tuple[Mapping[str, str | None], dict[str, Any]] | None = None
_PLUGIN_CONFIG_VALUES: tuple[ConfigPayload, dict[str, str], dict[str, str], dict[str, dict[str, Any]]] | None = None


def _environment_config() -> dict[str, Any]:
    """Decode explicit Pydantic settings without applying defaults."""
    from pydantic_settings import BaseSettings, EnvSettingsSource

    from .configset import _read_env_values
    from .schema import ArchiveBoxConfig

    global _ENV_SOURCE_VALUES
    # Pydantic's source readers inspect only model_fields and model_config;
    # they don't construct BaseSettings or call its source-loading machinery.
    source_model = cast(type[BaseSettings], ArchiveBoxConfig)
    env_source = EnvSettingsSource(source_model)
    env_values = _ENV_SOURCE_VALUES
    if env_values is None or env_values[0] != env_source.env_vars:
        values = _read_env_values(env_source)
        for key, field in ArchiveBoxConfig.model_fields.items():
            if field.alias and field.alias in values:
                values[key] = values.pop(field.alias)
        env_values = _ENV_SOURCE_VALUES = (env_source.env_vars, values)
    return copy.deepcopy(env_values[1])


def load_source_config(*, include_file: bool = True) -> archivebox.config.common.ArchiveBoxBaseConfig:
    """Bootstrap from the file and process before Machine is available."""
    from pydantic._internal._utils import deep_update
    from pydantic_settings import BaseSettings

    from .configset import IniConfigSettingsSource
    from .schema import ArchiveBoxConfig

    file_values = IniConfigSettingsSource(cast(type[BaseSettings], ArchiveBoxConfig))() if include_file else {}
    return _validate_source_config(deep_update(file_values, _environment_config()))


def _validate_source_config(values: dict[str, Any]) -> archivebox.config.common.ArchiveBoxBaseConfig:
    from .schema import ArchiveBoxConfig
    from django.conf import settings

    # Once Django has adopted the collection's signing key, its absence from
    # the INI file means it lives in the DB, not that each config read should
    # generate a new key. Besides reporting the wrong source value, those
    # random defaults invalidated otherwise-identical plugin config results.
    # During Django initialization, config.django already holds the bootstrap
    # config. Read it without re-importing that module or forcing lazy settings.
    if "SECRET_KEY" not in values:
        if settings.configured:
            values["SECRET_KEY"] = settings.SECRET_KEY
        elif bootstrap_config := getattr(sys.modules.get("archivebox.config.django"), "CONFIG", None):
            values["SECRET_KEY"] = bootstrap_config.SECRET_KEY
    # Validate with the plain model: pydantic routes BaseSettings.model_validate()
    # through BaseSettings.__init__, which would reload every source again.
    return ArchiveBoxConfig.model_validate(values)


@lru_cache(maxsize=1)
def _plugin_enabled_config_keys() -> dict[str, str]:
    from .schema import PLUGIN_CONFIG_SCHEMAS, ArchiveBoxConfig

    enabled_keys: dict[str, str] = {}
    for plugin_name, schema in PLUGIN_CONFIG_SCHEMAS.items():
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            continue
        enabled_key = f"{str(plugin_name).upper()}_ENABLED"
        if enabled_key in properties and (
            ArchiveBoxConfig.scope_for_key(enabled_key) == _SCOPE_CRAWL_EXECUTION or plugin_name.startswith("search_backend_")
        ):
            enabled_keys[str(plugin_name).lower()] = enabled_key
    return enabled_keys


def get_live_config_url(key: str) -> str:
    return f"{LIVE_CONFIG_BASE_URL}{quote(key)}/"


@lru_cache(maxsize=2)
def config_field_metadata(*, include_execution: bool = False) -> dict[str, dict[str, Any]]:
    """Return one centralized metadata map for core and plugin config fields."""
    from .configset import RUNTIME_REPORTING_CONFIG_KEYS
    from .schema import PLUGIN_CONFIG_SCHEMAS, ArchiveBoxBaseConfig, ArchiveBoxConfig

    metadata: dict[str, dict[str, Any]] = {}
    sections = _core_config_sections(ArchiveBoxBaseConfig)
    plugin_properties = _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)
    properties = ArchiveBoxConfig.model_json_schema(by_alias=False).get("properties", {})
    for key, field in ArchiveBoxConfig.model_fields.items():
        if (
            (not include_execution and ArchiveBoxConfig.scope_for_key(key) == _SCOPE_CRAWL_EXECUTION)
            or key in ArchiveBoxConfig.computed_config_keys
            or key in RUNTIME_REPORTING_CONFIG_KEYS
        ):
            continue
        default = field.default
        try:
            json.dumps(default)
        except TypeError:
            default = str(default)
        metadata[key] = {
            "plugin": "archivebox",
            "section": find_config_section(key, core_sections=sections, plugin_properties=plugin_properties),
            "type": config_field_type(key),
            "default": default,
            "description": field.description or "",
            "scope": ArchiveBoxConfig.scope_for_key(key),
            "sensitive": is_sensitive_config_key(key),
            "schema": properties.get(key, {}),
        }
    for plugin_name, schema in PLUGIN_CONFIG_SCHEMAS.items():
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            continue
        for key, prop in properties.items():
            if not isinstance(prop, Mapping) or key in _MACHINE_ONLY_CORE_KEYS or key in RUNTIME_REPORTING_CONFIG_KEYS:
                continue
            if not include_execution and ArchiveBoxConfig.scope_for_key(key) == _SCOPE_CRAWL_EXECUTION:
                continue
            metadata[key] = {
                **metadata.get(key, {}),
                "plugin": plugin_name,
                "section": "PLUGINS",
                "type": prop.get("type", metadata.get(key, {}).get("type", "string")),
                "default": prop.get("default", metadata.get(key, {}).get("default", "")),
                "description": prop.get("description", metadata.get(key, {}).get("description", "")),
                "scope": ArchiveBoxConfig.scope_for_key(key),
                "sensitive": bool(prop.get("x-sensitive")) or is_sensitive_config_key(key),
                "schema": dict(prop),
            }
    return metadata


def _core_config_sections(config_class) -> dict[str, str]:
    sections: dict[str, str] = {}
    for section_class in config_class._core_config_classes():
        section = str(section_class.model_fields["toml_section_header"].default)
        for key in section_class.model_fields:
            sections.setdefault(key, section)
    return sections


def find_config_section(
    key: str,
    *,
    core_sections: Mapping[str, str] | None = None,
    plugin_properties: Mapping[str, Any] | None = None,
) -> str:
    from archivebox.config import CONSTANTS_CONFIG

    from .schema import PLUGIN_CONFIG_SCHEMAS, ArchiveBoxBaseConfig

    if key in CONSTANTS_CONFIG:
        return "CONSTANT"
    # Metadata classifies hundreds of keys together; its schema maps can be
    # reused for that one build without retaining request or live config.
    if core_sections is None:
        for config_cls in ArchiveBoxBaseConfig._core_config_classes():
            if key in config_cls.model_fields:
                return str(config_cls.model_fields["toml_section_header"].default)
    elif key in core_sections:
        return core_sections[key]
    if key in (_plugin_config_properties(PLUGIN_CONFIG_SCHEMAS) if plugin_properties is None else plugin_properties):
        return "PLUGINS"
    return "DYNAMIC"


def find_config_default(key: str) -> str:
    from archivebox.config import CONSTANTS_CONFIG

    from .schema import ArchiveBoxConfig

    if key in CONSTANTS_CONFIG:
        return str(CONSTANTS_CONFIG[key])

    field = ArchiveBoxConfig.model_fields.get(key)
    if field is None:
        return ""
    default_val = field.default
    if callable(default_val):
        default_val = inspect.getsource(default_val).split("lambda", 1)[-1].split(":", 1)[-1].replace("\n", " ").strip()
        if default_val.count(")") > default_val.count("("):
            default_val = default_val[:-1]
    else:
        default_val = str(default_val)
    return default_val


def config_field_type(key: str) -> str:
    from .schema import ArchiveBoxConfig

    field = ArchiveBoxConfig.model_fields.get(key)
    if field is None:
        return "str"
    annotation = field.annotation
    return getattr(annotation, "__name__", None) or str(annotation)


def find_config_type(key: str) -> str:
    return config_field_type(key)


def _config_source_inputs(
    machine: Any,
    merged_config: Mapping[str, Any] | archivebox.config.common.ArchiveBoxBaseConfig,
) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    from archivebox.machine.models import _sanitize_machine_config

    from .configset import BaseConfigSet
    from .constants import CONSTANTS

    if machine is None:
        persisted = ("File", _normalize_legacy_archivedotorg_config(BaseConfigSet.load_from_file(CONSTANTS.CONFIG_FILE)))
    else:
        machine_config = _sanitize_machine_config(machine.config, lib_dir=merged_config.get("ABXPKG_LIB_DIR"))
        persisted = ("Machine", normalize_runtime_config(machine_config, exclude_runtime_derived=True, json_safe=False))
    return (("Environment", _normalize_legacy_archivedotorg_config({key.upper(): value for key, value in os.environ.items()})), persisted)


def find_config_source(
    key: str,
    merged_config: Mapping[str, Any] | archivebox.config.common.ArchiveBoxBaseConfig,
    *,
    machine: Any = None,
    source_inputs: tuple[tuple[str, Mapping[str, Any]], ...] | None = None,
    plugin_properties: Mapping[str, dict[str, Any]] | None = None,
) -> str:
    """Classify current-machine inputs; values remain owned by get_config()."""
    from .configset import RUNTIME_REPORTING_CONFIG_KEYS
    from .schema import PLUGIN_CONFIG_SCHEMAS, ArchiveBoxConfig

    if source_inputs is None:
        if machine is None:
            from archivebox.machine.models import Machine

            machine = Machine.current_readonly(fields=("config",))
        source_inputs = _config_source_inputs(machine, merged_config)

    if key in RUNTIME_REPORTING_CONFIG_KEYS:
        return "Environment" if any(source == "Environment" and key in inputs for source, inputs in source_inputs) else "Derived"
    if plugin_properties is None:
        plugin_properties = _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)
    prop = plugin_properties.get(key)
    candidate = key
    visited: set[str] = set()
    while candidate not in visited:
        visited.add(candidate)
        candidate_prop = plugin_properties.get(candidate) or {}
        input_names = [candidate, *candidate_prop.get("x-aliases", [])]
        field = ArchiveBoxConfig.model_fields.get(candidate)
        if field is not None and field.alias:
            input_names.append(field.alias)
        for source, inputs in source_inputs:
            for input_name in input_names:
                # Also support callers providing their own raw source inputs,
                # without copying every source map for every config field.
                if input_name in inputs or (input_name == "ARCHIVEDOTORG_ENABLED" and "SAVE_ARCHIVE_DOT_ORG" in inputs):
                    return source
        fallback = candidate_prop.get("x-fallback")
        if not fallback or fallback not in merged_config or merged_config.get(candidate) != merged_config[fallback]:
            break
        candidate = str(fallback)

    if key in ArchiveBoxConfig.computed_config_keys or key in ArchiveBoxConfig.runtime_derived_config_keys():
        return "Derived"
    if key in _plugin_enabled_config_keys().values() and merged_config.get("PLUGINS"):
        return find_config_source("PLUGINS", merged_config, source_inputs=source_inputs, plugin_properties=plugin_properties)
    if prop is not None:
        return "Plugin Default"
    return "Default"


def get_config_with_sources(*, machine: Any = None) -> dict[str, dict[str, Any]]:
    """Resolve current-machine settings and label their existing input sources.

    Returns internal, unredacted values for forms; it does not persist state or
    introduce another value resolver. Crawl/Persona frozen semantics stay in
    get_config(), and are deliberately outside this machine-only projection.
    """
    from .schema import PLUGIN_CONFIG_SCHEMAS

    if machine is None:
        from archivebox.machine.models import Machine

        machine = Machine.current_readonly(fields=("config",))
    values = get_config(machine=machine).model_dump(mode="json")
    source_inputs = _config_source_inputs(machine, values)
    # Source labels all look up the same aliases and fallbacks. Flatten the
    # schema once for the form instead of rebuilding it for every field.
    plugin_properties = _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)
    return {
        key: {"value": value, "source": find_config_source(key, values, source_inputs=source_inputs, plugin_properties=plugin_properties)}
        for key, value in values.items()
    }


_last_request_config: tuple[tuple[str, str], Any, dict[str, Any]] | None = None


def get_request_config(request: Any, *, resolve_plugins: bool = False) -> archivebox.config.common.ArchiveBoxBaseConfig:
    """Return the per-request ArchiveBox config, upgrading to plugin resolution if needed."""
    global _last_request_config
    request_state = request.__dict__
    request_config = request_state.get("archivebox_config")
    request_config_resolves_plugins = bool(request_state.get("_archivebox_config_resolves_plugins", False))
    if request_config is None or (resolve_plugins and not request_config_resolves_plugins):
        from django.apps import apps
        from django.db import DatabaseError

        if "_archivebox_config_machine" not in request_state:
            machine = None
            try:
                if apps.ready:
                    from archivebox.machine.models import Machine

                    machine = Machine.current_readonly(fields=("config",))
            except (DatabaseError, ImportError, RuntimeError, TypeError, ValueError):
                pass
            # Core and plugin resolution share one committed config per request.
            # The next request reads fresh DB state, independent of the file mirror.
            request._archivebox_config_machine = machine
        machine = request._archivebox_config_machine
        # Every card still reads the committed Machine row. Avoid revalidating
        # the same settings hundreds of times during a replay, without sharing
        # mutable lists or host-specific policy between requests. Plugin
        # resolution has additional inputs and must run independently.
        # Bootstrap settings contain file values that may since have been
        # removed from the row. Only cache the inputs used by this request.
        key = None if resolve_plugins or machine is None else (json.dumps(_environment_config()), json.dumps(machine.config))
        cached = _last_request_config
        if cached is not None and key == cached[0]:
            # Pydantic already copies the field dictionary. Only descend into
            # mutable values, not hundreds of scalar settings and field names.
            request_config = cached[1].model_copy()
            vars(request_config).update(copy.deepcopy(cached[2]))
        else:
            request_config = get_config(
                machine=machine,
                include_machine=machine is not None,
                resolve_plugins=resolve_plugins,
            )
            if key is not None:
                template = request_config.model_copy(deep=True)
                mutable = {k: v for k, v in vars(template).items() if type(v) not in (str, int, bool, float, type(None))}
                _last_request_config = (key, template, mutable)
        # First-run host checks still need the configured mode after the host
        # below resolves "auto" into its effective replay policy.
        request._archivebox_config_security_mode = request_config.SERVER_SECURITY_MODE
        request._archivebox_config_resolves_plugins = resolve_plugins
    if request_config.SERVER_SECURITY_MODE == "auto":
        request_host = (urlparse(f"//{request.get_host()}").hostname or "").lower().rstrip(".")
        effective_mode = "safe-subdomains-fullreplay" if request_host.endswith(".localhost") else "safe-onedomain-nojsreplay"
        request_config = request_config.model_copy(update={"SERVER_SECURITY_MODE": effective_mode})
    request.archivebox_config = request_config
    return request_config


def get_config(
    defaults: ConfigOverrides | None = None,
    overrides: ConfigOverrides | None = None,
    base_config: archivebox.config.common.ArchiveBoxBaseConfig | Mapping[str, object] | None = None,
    persona: Any = None,
    crawl: Any = None,
    snapshot: Any = None,
    machine: Any = None,
    include_machine: bool = True,
    resolve_plugins: bool = True,
    redact_sensitive: bool = False,
    include_file: bool = True,
    include_env: bool = True,
) -> archivebox.config.common.ArchiveBoxBaseConfig:
    """Use Machine or its file mirror, then Persona, Crawl, Snapshot and overrides.

    Explicit environment settings win at execution time. When freezing a
    crawl, omit this node's environment so it stays local to this process.
    """
    from pydantic._internal._utils import deep_update
    from .configset import RUNTIME_REPORTING_CONFIG_KEYS, BaseConfigSet, decode_config_inputs
    from .constants import CONSTANTS
    from .schema import _BOOL_ADAPTER, ArchiveBoxBaseConfig, ArchiveBoxConfig

    global _PLUGIN_CONFIG_VALUES

    if crawl is None and snapshot is not None:
        crawl = snapshot.crawl

    crawl_config_base = crawl is not None and base_config is None
    frozen_config = normalize_runtime_config(
        crawl.config if crawl is not None else None,
        exclude_crawl_execution=True,
        exclude_keys=host_config_keys(),
        json_safe=False,
    )

    if include_machine and machine is None:
        from django.apps import apps

        # Bootstrap config is resolved before Django can query a Machine.
        if apps.ready:
            from django.db import DatabaseError

            try:
                from archivebox.machine.models import Machine

                machine = Machine.current_readonly(fields=("config",))
            except (DatabaseError, ImportError, RuntimeError, TypeError, ValueError):
                machine = None

    if persona is None and crawl is not None:
        persona = crawl.resolve_persona()

    config_data: ConfigPayload = dict(defaults or {})
    config_data["PERSONAS_DIR"] = str(CONSTANTS.PERSONAS_DIR)
    base_config_payload: ConfigPayload = {}
    # Even an empty Machine row is authoritative. Its mirror can be stale
    # after a remote edit or an unsuccessful write to the local filesystem.
    persisted = {}
    if include_machine and machine is not None:
        persisted = machine.config or {}
        if resolve_plugins:
            from archivebox.machine.models import _sanitize_machine_config

            persisted = _sanitize_machine_config(persisted)
    elif include_file and base_config is None:
        persisted = BaseConfigSet.load_from_file(CONSTANTS.CONFIG_FILE)

    if ("SAVE_ARCHIVE_DOT_ORG" in persisted or "SAVE_ARCHIVE_DOT_ORG" in os.environ) and "SAVE_ARCHIVE_DOT_ORG" not in _WARNED_CONFIG_TYPOS:
        rprint("[!] SAVE_ARCHIVE_DOT_ORG is deprecated; use ARCHIVEDOTORG_ENABLED instead.", file=sys.stderr, markup=False)
        _WARNED_CONFIG_TYPOS.add("SAVE_ARCHIVE_DOT_ORG")

    persisted = normalize_runtime_config(
        persisted,
        exclude_runtime_derived=True,
        exclude_keys=RUNTIME_REPORTING_CONFIG_KEYS,
        json_safe=False,
    )
    # A supplied base replaces the process defaults for standalone callers
    # such as the historical crawl migration.
    env = _environment_config() if include_env and base_config is None else {}
    masked = set(env)
    # Saved permissions control access to the object on every server. A
    # different node's public default must never publish a private capture.
    masked.discard("PERMISSIONS")
    plugin_env: dict[str, str] = {}
    resolver = None
    if resolve_plugins:
        from archivebox.plugins.discovery import get_plugin_config_resolver

        resolver = get_plugin_config_resolver()
        if include_env:
            # abx-dl and the base plugin own alias precedence, coercion and
            # fallback. Keep raw environment strings separate from saved JSON.
            plugin_env = _plugin_user_config(_plugin_input_config({key.upper(): value for key, value in os.environ.items()}))
            masked.update(resolver.canonical_key(key) for key in plugin_env if key not in ArchiveBoxConfig.model_fields)
    for key in tuple(masked):
        # Pydantic accepts either spelling and prefers the alias when both
        # are present. A saved alias must not shadow the environment.
        field = ArchiveBoxConfig.model_fields.get(key)
        if field and field.alias:
            masked.add(field.alias)
    for key in masked:
        frozen_config.pop(key, None)
        persisted.pop(key, None)
    if base_config is not None:
        if isinstance(base_config, ArchiveBoxBaseConfig):
            base_config_payload.update(base_config.model_dump(mode="json"))
        else:
            base_config_payload.update(dict(base_config))
        config_data.update(normalize_runtime_config(base_config_payload, exclude_runtime_derived=True, json_safe=False))
    else:
        inputs = deep_update(decode_config_inputs(ArchiveBoxConfig, persisted), env)
        legacy_permissions = permissions_from_legacy_public_flags(inputs)
        if legacy_permissions:
            inputs["PERMISSIONS"] = legacy_permissions
        # An explicit empty BASE_URL selects first-run setup. Only legacy
        # settings without that key can infer an origin from allowed hosts.
        if "BASE_URL" not in inputs:
            legacy_base_url = base_url_from_legacy_server_config({**inputs, **os.environ} if include_env else inputs)
            if legacy_base_url:
                inputs["BASE_URL"] = legacy_base_url
        base_config_model = _validate_source_config(inputs)
        config_data.update(
            normalize_runtime_config(base_config_model.model_dump(mode="json"), exclude_runtime_derived=True, json_safe=False),
        )

    scope_overrides: ConfigPayload = dict(persisted) if base_config is not None else {}
    if crawl_config_base:
        config_data.update(frozen_config)

    if persona is not None:
        persona_config = normalize_runtime_config(
            persona.get_derived_config(),
            exclude_runtime_derived=not crawl_config_base,
            exclude_keys=host_config_keys(),
            json_safe=False,
        )
        if crawl_config_base and crawl is not None:
            scope_by_key = ArchiveBoxConfig._scope_by_key()
            crawl_keys = set(dict(crawl.config or {}))
            # A saved selector already incorporates the persona's enable
            # defaults. Reapplying them would undo the user's Add form choices.
            # Keep execution settings such as timeouts and the worker's env.
            if parse_plugin_selection(frozen_config.get("PLUGINS")) is not None:
                for key in _plugin_enabled_config_keys().values():
                    if key not in machine_only_config_keys():
                        persona_config.pop(key, None)
            persona_config = {
                key: value
                for key, value in persona_config.items()
                if scope_by_key.get(key) == _SCOPE_CRAWL_EXECUTION or key not in crawl_keys
            }
        # Merge individual overrides so an unrelated Machine setting survives.
        for key in plugin_execution_maps().keys() & persona_config.keys():
            base = scope_overrides.get(key, config_data.get(key))
            if isinstance(base, dict) and isinstance(persona_config[key], dict):
                persona_config[key] = deep_update(base, persona_config[key])
        scope_overrides.update(persona_config)

    if crawl is not None and crawl.config and not crawl_config_base:
        scope_overrides.update(frozen_config)

    if snapshot is not None and snapshot.config:
        scope_overrides.update(
            normalize_runtime_config(snapshot.config, exclude_crawl_execution=True, exclude_keys=host_config_keys(), json_safe=False),
        )

    if overrides:
        scope_overrides.update(
            normalize_runtime_config(
                overrides,
                exclude_crawl_execution=True,
                exclude_keys=host_config_keys()
                if persona is not None or crawl is not None or snapshot is not None
                else RUNTIME_REPORTING_CONFIG_KEYS,
                json_safe=False,
            ),
        )

    legacy_scope_permissions = permissions_from_legacy_public_flags(scope_overrides)
    if legacy_scope_permissions:
        scope_overrides["PERMISSIONS"] = legacy_scope_permissions

    # Remove masked values before plugin fallback resolution and before
    # restoring frozen values. Reapplying raw env strings after resolution
    # would undo plugin interpolation and typed conversion.
    for key in masked:
        scope_overrides.pop(key, None)
    archivebox_scope_overrides = {key: value for key, value in scope_overrides.items() if key in _archivebox_config_input_names()}
    config_data.update(archivebox_scope_overrides)

    explicit_plugin_enabled_keys: set[str] = set()
    if resolve_plugins:
        plugin_global_config = {key: str(value) if isinstance(value, Path) else value for key, value in config_data.items()}
        # A selector on a queued crawl replaces ambient Machine flags. A
        # container can still force a selector or disable individual hooks.
        selector = env.get("PLUGINS", frozen_config.get("PLUGINS") if crawl_config_base else None)
        selected = parse_plugin_selection(selector)
        explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(plugin_env))
        if selected is None:
            explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(persisted))
        else:
            explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(persisted) & machine_only_config_keys())
        if "PLUGINS" not in env:
            explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(scope_overrides))
        plugin_user_config = _plugin_user_config(_plugin_input_config({**persisted, **scope_overrides}))

        # Resolve the shared fallback/alias graph once for identical inputs.
        # Startup and each HTTP request read the same Machine/INI/env settings
        # repeatedly. Core-only explicit inputs (e.g. the DB signing-key mirror)
        # cannot affect plugin resolution and must not invalidate these results.
        # Keep all global values: plugin strings can interpolate core settings.
        # Compare values, not timestamps or identities, so live
        # edits still take effect immediately. Keep only the last result and
        # copy both inputs and outputs to isolate mutable plugin config values.
        resolved = _PLUGIN_CONFIG_VALUES
        if resolved is None or resolved[0] != plugin_global_config or resolved[1] != plugin_user_config or resolved[2] != plugin_env:
            assert resolver is not None
            sections = resolver.resolve(
                global_config=plugin_global_config,
                user_config=plugin_user_config,
                environ=plugin_env,
            )
            resolved = _PLUGIN_CONFIG_VALUES = (copy.deepcopy(plugin_global_config), plugin_user_config, plugin_env, sections)
        plugin_sections = copy.deepcopy(resolved[3])
        for plugin_config in plugin_sections.values():
            for key, value in plugin_config.items():
                if key in ArchiveBoxBaseConfig.model_fields and key not in archivebox_scope_overrides and key not in base_config_payload:
                    continue
                config_data[key] = value
        if base_config_payload:
            config_data.update(
                {
                    key: value
                    for key, value in normalize_runtime_config(base_config_payload, exclude_runtime_derived=True, json_safe=False).items()
                    if key in _archivebox_config_input_names()
                },
            )
        if crawl_config_base:
            config_data.update(frozen_config)
        config_data.update(archivebox_scope_overrides)
        if selected is not None:
            for enabled_key in _plugin_enabled_config_keys().values():
                if enabled_key not in machine_only_config_keys() and enabled_key not in explicit_plugin_enabled_keys:
                    config_data.pop(enabled_key, None)

    config_data = decode_config_inputs(ArchiveBoxConfig, config_data)

    for key, prop in plugin_execution_maps().items():
        if isinstance(values := config_data.get(key), dict):
            config_data[key] = deep_update(prop.get("default", {}), values)

    config = ArchiveBoxConfig.model_validate(config_data)
    if config.SERVER_SECURITY_MODE == "auto":
        base_host = (urlparse(config.BASE_URL if "://" in config.BASE_URL else f"//{config.BASE_URL}").hostname or "").lower()
        if base_host.endswith(".localhost"):
            config = config.model_copy(update={"SERVER_SECURITY_MODE": "safe-subdomains-fullreplay"})
    for key in explicit_plugin_enabled_keys:
        if key in config_data:
            setattr(config, key, _BOOL_ADAPTER.validate_python(config_data[key]))
    if parse_plugin_selection(config.PLUGINS) is not None:
        config._derive_plugin_enabled_config(respect_current_enabled=True)
    if redact_sensitive:
        for key in type(config).model_fields:
            value = config[key]
            if is_sensitive_config_key(key) and value not in (None, ""):
                setattr(config, key, SENSITIVE_CONFIG_VALUE_REDACTED)
    archiving_warning_key = (config.TIMEOUT, config.USE_COLOR)
    if archiving_warning_key not in _WARNED_ARCHIVING_CONFIGS:
        config.warn_if_invalid()
        _WARNED_ARCHIVING_CONFIGS.add(archiving_warning_key)
    return config


def get_all_configs() -> dict[str, archivebox.config.common.BaseConfigSet]:
    """Get all config section objects as a dictionary."""
    from .schema import (
        AllauthConfig,
        ArchivingConfig,
        DatabaseConfig,
        GeneralConfig,
        LDAPConfig,
        SearchBackendConfig,
        ServerConfig,
        ShellConfig,
        StorageConfig,
    )

    resolved = get_config(resolve_plugins=False).model_dump(mode="json")
    # Each section owns its header; the merged model inherits SHELL_CONFIG.
    resolved.pop("toml_section_header", None)
    return {
        "SHELL_CONFIG": ShellConfig.model_validate(resolved),
        "STORAGE_CONFIG": StorageConfig.model_validate(resolved),
        "GENERAL_CONFIG": GeneralConfig.model_validate(resolved),
        "SERVER_CONFIG": ServerConfig.model_validate(resolved),
        "DATABASE_CONFIG": DatabaseConfig.model_validate(resolved),
        "ARCHIVING_CONFIG": ArchivingConfig.model_validate(resolved),
        "SEARCH_BACKEND_CONFIG": SearchBackendConfig.model_validate(resolved),
        "LDAP_CONFIG": LDAPConfig.model_validate(resolved),
        "ALLAUTH_CONFIG": AllauthConfig.model_validate(resolved),
    }
