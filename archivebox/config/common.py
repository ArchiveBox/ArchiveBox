from __future__ import annotations

__package__ = "archivebox.config"

import copy
import inspect
import json
import os
import re
import secrets
import shutil
import sys
from collections.abc import Mapping
from datetime import timedelta
from functools import cache, lru_cache
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import quote, urlparse

from abx_plugins.plugins.base.utils import build_config_model
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter, create_model, field_validator, model_validator
from pydantic._internal._utils import deep_update
from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict

from archivebox.config.configset import (
    COMPUTED_CONFIG_KEYS,
    RUNTIME_REPORTING_CONFIG_KEYS,
    BaseConfigSet,
    IniConfigSettingsSource,
    decode_config_inputs,
)
from archivebox.plugins.selection import parse_plugin_selection

from .constants import CONSTANTS
from .allauth import AllauthConfig
from .ldap import LDAPConfig
from .permissions import IN_DOCKER
from .version import get_BUILD_TIME, get_COMMIT_HASH

ConfigOverrides = Mapping[str, object]
ConfigPayload = dict[str, object]
PluginSchemaDocuments = dict[str, dict[str, Any]]
LIVE_CONFIG_BASE_URL = "/admin/environment/config/"


def _is_cookie_file_config_key(key: str) -> bool:
    return key in {"COOKIES_FILE", "AUTH_STORAGE_FILE"} or key.endswith("_COOKIES_FILE")


def _resolve_cookie_file_paths(config: dict[str, Any]) -> dict[str, Any]:
    """Keep collection-relative auth paths valid after hooks change cwd."""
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
# Building a TypeAdapter compiles a pydantic validator; get_config() used to build one
# per explicit *_ENABLED input on every call, though bool's validator never changes.
_BOOL_ADAPTER = TypeAdapter(bool, config=ConfigDict(defer_build=True))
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
def machine_only_config_keys() -> frozenset[str]:
    """Machine owns service settings, not shared capture dependencies."""
    owned = _plugin_config_properties({name: schema for name, schema in PLUGIN_CONFIG_SCHEMAS.items() if name in SYSTEM_PLUGIN_NAMES})
    shared = _plugin_config_properties({name: schema for name, schema in PLUGIN_CONFIG_SCHEMAS.items() if name not in SYSTEM_PLUGIN_NAMES})
    return (
        _MACHINE_ONLY_CORE_KEYS
        | _MACHINE_ONLY_PLUGIN_RUNTIME_KEYS
        | frozenset(input_name for key in owned.keys() - shared.keys() for input_name in (key, *(owned[key].get("x-aliases") or ())))
    )


@cache
def host_config_keys() -> frozenset[str]:
    return machine_only_config_keys() | RUNTIME_REPORTING_CONFIG_KEYS


@lru_cache(maxsize=1)
def _plugin_sensitive_config_keys() -> frozenset[str]:
    sensitive_keys: set[str] = set()
    for prop_key, prop_schema in _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS).items():
        if isinstance(prop_schema, Mapping) and prop_schema.get("x-sensitive"):
            sensitive_keys.add(str(prop_key))
    return frozenset(sensitive_keys)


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
    config: BaseConfigSet | Mapping[str, Any] | str | None,
    *,
    only_crawl_execution: bool = False,
    exclude_runtime_derived: bool = False,
    exclude_crawl_execution: bool = False,
    exclude_keys: frozenset[str] = frozenset(),
    json_safe: bool = True,
) -> dict[str, Any]:
    """Return config filtered for runtime/frozen usage, optionally JSON-safe."""
    if config is None:
        return {}
    if isinstance(config, BaseConfigSet):
        config = config.model_dump(mode="json")
    elif isinstance(config, str):
        config = json.loads(config)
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
    base_config: ArchiveBoxBaseConfig | Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Build the frozen crawl config stored on Crawl.config at creation time."""
    explicit_overrides = set(overrides or {})
    plugin_owned_keys = set(_plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)) - set(ArchiveBoxBaseConfig.model_fields)
    effective = get_config(
        persona=persona,
        base_config=base_config,
        overrides=normalize_runtime_config(overrides, exclude_keys=host_config_keys()),
    )
    frozen = effective.for_crawl_frozen()
    # Persona-owned plugin values stay live unless the crawl explicitly overrides them.
    if persona is not None:
        persona_config = persona.get_derived_config()
        for key in plugin_owned_keys - explicit_overrides:
            if key in persona_config:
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


class ShellConfig(BaseConfigSet):
    toml_section_header: str = "SHELL_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    DEBUG: bool = Field(default="--debug" in sys.argv)

    IS_TTY: bool = Field(default=sys.stdout.isatty())
    USE_COLOR: bool = Field(default=sys.stdout.isatty())
    SHOW_PROGRESS: bool = Field(default=sys.stdout.isatty())

    IN_DOCKER: bool = Field(default=IN_DOCKER)
    IN_QEMU: bool = Field(default=False)

    ANSI: dict[str, str] = Field(
        default_factory=lambda: CONSTANTS.DEFAULT_CLI_COLORS if sys.stdout.isatty() else CONSTANTS.DISABLED_CLI_COLORS,
    )

    @property
    def TERM_WIDTH(self) -> int:
        if not self.IS_TTY:
            return 200
        return shutil.get_terminal_size((140, 10)).columns

    @property
    def COMMIT_HASH(self) -> str | None:
        return get_COMMIT_HASH()

    @property
    def BUILD_TIME(self) -> str:
        return get_BUILD_TIME()


class StorageConfig(BaseConfigSet):
    toml_section_header: str = "STORAGE_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    # TMP_DIR must be a local, fast, readable/writable dir by archivebox user,
    # must be a short path due to unix path length restrictions for socket files (<90 chars)
    # must be a local SSD/tmpfs for speed and because bind mounts/network mounts/FUSE dont support unix sockets
    TMP_DIR: Path = Field(default=CONSTANTS.DEFAULT_TMP_DIR, json_schema_extra={"scope": _SCOPE_CRAWL_EXECUTION})

    # ABXPKG_LIB_DIR must be a local, fast, readable/writable dir by archivebox user,
    # must be able to contain executable binaries (up to 5GB size)
    # should not be a remote/network/FUSE mount for speed reasons, otherwise extractors will be slow
    ABXPKG_LIB_DIR: Path = Field(default=CONSTANTS.DEFAULT_ABXPKG_LIB_DIR, json_schema_extra={"scope": _SCOPE_CRAWL_EXECUTION})

    HASHES_COLLECTION_DEDUP: bool = Field(
        default=False,
        json_schema_extra={"scope": _SCOPE_CRAWL_FROZEN},
        description="Save disk space by sharing identical retained files across sealed snapshots with the same owner, persona and visibility.",
    )
    OUTPUT_PERMISSIONS: str = Field(default="644")
    ENFORCE_ATOMIC_WRITES: bool = Field(default=True)
    ALLOW_NO_UNIX_SOCKETS: bool = Field(default=False, alias="ARCHIVEBOX_ALLOW_NO_UNIX_SOCKETS")


class GeneralConfig(BaseConfigSet):
    toml_section_header: str = "GENERAL_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    TAG_SEPARATOR_PATTERN: str = Field(default=r"[,]")


class ServerConfig(BaseConfigSet):
    toml_section_header: str = "SERVER_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    SERVER_SECURITY_MODES: ClassVar[tuple[str, ...]] = (
        "auto",
        "safe-subdomains-fullreplay",
        "safe-onedomain-nojsreplay",
        "unsafe-onedomain-noadmin",
        "danger-onedomain-fullreplay",
    )

    # Source config is validated on request paths before the persisted key is
    # applied. Draw randomness once rather than releasing/reacquiring the GIL
    # for each character of an unused default. Fifty URL-safe characters retain
    # 300 random bits, and explicit/persisted keys still bypass this factory.
    SECRET_KEY: str = Field(default_factory=lambda: secrets.token_urlsafe(38)[:50])
    BIND_ADDR: str = Field(default="127.0.0.1:5797")
    BASE_URL: str = Field(default="")
    ALLOWED_HOSTS: str = Field(default="*")
    CSRF_TRUSTED_ORIGINS: str = Field(default="")
    SERVER_SECURITY_MODE: str = Field(default="auto")

    SNAPSHOTS_PER_PAGE: int = Field(
        default=50,
        ge=1,
        description="Number of rows that render in table and list UIs in the web interface.",
    )
    FOOTER_INFO: str = Field(
        default="Content is hosted for personal archiving purposes only.  Contact server owner for any takedown requests.",
    )
    PUBLIC_INDEX: bool = Field(
        default=True,
        description="Let visitors browse and search public snapshots without signing in, so you can share your archive as a searchable collection.",
    )
    PUBLIC_ADD_VIEW: bool = Field(
        default=False,
        description="Let visitors submit URLs for your server to archive without signing in, so others can contribute to your collection.",
    )
    REWRITE_ARCHIVED_LINKS: bool = Field(
        default=False,
        description="When a saved page links to a URL with a public snapshot, open that saved copy to keep browsing within your archive.",
    )

    ADMIN_USERNAME: str | None = Field(default=None)
    ADMIN_PASSWORD: str | None = Field(default=None)

    REVERSE_PROXY_USER_HEADER: str = Field(default="Remote-User")
    REVERSE_PROXY_WHITELIST: str = Field(default="")
    LOGOUT_REDIRECT_URL: str = Field(default="/")

    @field_validator("SERVER_SECURITY_MODE", mode="after")
    def validate_server_security_mode(cls, v: str) -> str:
        mode = (v or "").strip().lower()
        if mode not in cls.SERVER_SECURITY_MODES:
            raise ValueError(f"SERVER_SECURITY_MODE must be one of: {', '.join(cls.SERVER_SECURITY_MODES)}")
        return mode

    @property
    def USES_SUBDOMAIN_ROUTING(self) -> bool:
        if self.SERVER_SECURITY_MODE == "safe-subdomains-fullreplay":
            return True
        if self.SERVER_SECURITY_MODE != "auto":
            return False

        base_host = (urlparse(self.BASE_URL if "://" in self.BASE_URL else f"//{self.BASE_URL}").hostname or "").lower()
        if base_host:
            return base_host.endswith(".localhost")

        bind_host = (urlparse(f"//{self.BIND_ADDR}").hostname or "").lower()
        return bind_host in {"", "0.0.0.0", "127.0.0.1", "::", "::1", "localhost"}

    @property
    def ENABLES_FULL_JS_REPLAY(self) -> bool:
        return self.USES_SUBDOMAIN_ROUTING or self.SERVER_SECURITY_MODE in (
            "safe-subdomains-fullreplay",
            "unsafe-onedomain-noadmin",
            "danger-onedomain-fullreplay",
        )

    @property
    def CONTROL_PLANE_ENABLED(self) -> bool:
        return self.SERVER_SECURITY_MODE != "unsafe-onedomain-noadmin"

    @property
    def BLOCK_UNSAFE_METHODS(self) -> bool:
        return self.SERVER_SECURITY_MODE == "unsafe-onedomain-noadmin"

    @property
    def SHOULD_NEUTER_RISKY_REPLAY(self) -> bool:
        return self.SERVER_SECURITY_MODE in ("auto", "safe-onedomain-nojsreplay")

    @property
    def IS_UNSAFE_MODE(self) -> bool:
        return self.SERVER_SECURITY_MODE == "unsafe-onedomain-noadmin"

    @property
    def IS_DANGEROUS_MODE(self) -> bool:
        return self.SERVER_SECURITY_MODE == "danger-onedomain-fullreplay"

    @property
    def IS_LOWER_SECURITY_MODE(self) -> bool:
        return self.SERVER_SECURITY_MODE in (
            "unsafe-onedomain-noadmin",
            "danger-onedomain-fullreplay",
        )


@lru_cache(maxsize=16)
def _default_sqlite_journal_mode(database_name: str) -> str:
    if not IN_DOCKER:
        return "WAL"

    # Native Linux bind mounts share the kernel's locks and mmap; Docker alone
    # does not make WAL unsafe. DELETE there lets any slow reader block tiny
    # writes. Desktop VM shares (virtiofs/9p/FUSE), network filesystems and
    # unknown mounts keep rollback journaling: their host-side readers may not
    # share SQLite's -shm locking domain. Inspect the DB mount, not archive/.
    database_path = Path(database_name).expanduser().resolve()
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return "DELETE"
    filesystem = ""
    mount_depth = -1
    for line in mounts:
        fields, separator, details = line.partition(" - ")
        if not separator:
            continue
        mount_path = fields.split()[4]
        mount_path = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), mount_path)
        mount = Path(mount_path)
        if database_path.is_relative_to(mount) and len(mount.parts) > mount_depth:
            filesystem = details.split()[0]
            mount_depth = len(mount.parts)
    return "WAL" if filesystem in {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "overlay", "tmpfs", "f2fs"} else "DELETE"


class DatabaseConfig(BaseConfigSet):
    toml_section_header: str = "DATABASE_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    DATABASE_ENGINE: str = Field(
        default="sqlite",
        alias="ARCHIVEBOX_DATABASE_ENGINE",
        pattern=r"(?i)^(sqlite|postgres|postgresql)$",
    )
    DATABASE_NAME: str = Field(default=str(CONSTANTS.DATABASE_FILE), alias="ARCHIVEBOX_DATABASE_NAME")
    DATABASE_HOST: str = Field(default="127.0.0.1", alias="ARCHIVEBOX_DATABASE_HOST")
    DATABASE_PORT: int = Field(default=5432, alias="ARCHIVEBOX_DATABASE_PORT", ge=1, le=65535)
    DATABASE_USER: str = Field(default="archivebox", alias="ARCHIVEBOX_DATABASE_USER")
    DATABASE_PASSWORD: str = Field(default="", alias="ARCHIVEBOX_DATABASE_PASSWORD")
    SQLITE_JOURNAL_MODE: str = Field(
        default_factory=lambda data: _default_sqlite_journal_mode(str(data["DATABASE_NAME"])),
        alias="ARCHIVEBOX_SQLITE_JOURNAL_MODE",
        pattern=r"(?i)^(DELETE|TRUNCATE|PERSIST|WAL)$",
    )
    SQLITE_MMAP_SIZE: int = Field(
        default=0 if CONSTANTS.IN_DOCKER else 134217728,
        alias="ARCHIVEBOX_SQLITE_MMAP_SIZE",
        ge=0,
        description="SQLite memory mapping limit in bytes.",
    )
    SQLITE_BUSY_TIMEOUT: float = Field(default=30.0, alias="ARCHIVEBOX_SQLITE_BUSY_TIMEOUT", ge=0)
    SQLITE_LOCK_RETRY_TIMEOUT: float = Field(default=60.0, alias="ARCHIVEBOX_SQLITE_LOCK_RETRY_TIMEOUT", ge=0)
    SQLITE_LOCK_RETRY_INTERVAL: float = Field(
        default=5.0,
        alias="ARCHIVEBOX_SQLITE_LOCK_RETRY_INTERVAL",
        gt=0,
        description="Seconds between database lock retries.",
    )

    @model_validator(mode="after")
    def reject_shared_filesystem_sqlite_wal(self):
        if (
            IN_DOCKER
            and self.DATABASE_ENGINE.lower() == "sqlite"
            and self.SQLITE_JOURNAL_MODE.upper() == "WAL"
            and _default_sqlite_journal_mode(self.DATABASE_NAME) != "WAL"
        ):
            raise ValueError(
                "SQLITE_JOURNAL_MODE=WAL requires a local filesystem with shared SQLite locking; "
                "keep the database on a local Docker volume, use DELETE for host/VM shared mounts, or use PostgreSQL",
            )
        return self


# Configuration derived from native controls rather than edited as a raw value.
UI_MANAGED_CONFIG_KEYS = frozenset({"PLUGINS"})


class ArchivingConfig(BaseConfigSet):
    toml_section_header: str = "ARCHIVING_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_CRAWL_FROZEN)

    PLUGINS: str = Field(
        default="",
        description=("Internal capture plugin selector. Blank inherits the enabled plugins."),
    )
    PARSER: str = Field(default="auto", description="Parser used to read the submitted Crawl input document.")
    CRAWL_DISCOVERY_PLUGINS: str = Field(
        default="",
        json_schema_extra={"x-advanced": True},
        description=(
            "Comma-separated plugins whose discovered URLs may create child snapshots. "
            "Empty accepts every plugin. Does not change explicit seeds, plugin execution, or saved outputs."
        ),
    )

    ONLY_NEW: bool = Field(
        default=True,
        description=(
            "Skip URLs that already have a snapshot in this collection, so each crawl focuses on new pages. Turn off to capture them again."
        ),
    )
    INDEX_ONLY: bool = Field(default=False, json_schema_extra={"x-advanced": True})

    TIMEOUT: int = Field(default=60)
    CRAWL_MAX_URLS: int = Field(
        default=10_000,
        description="Limit the number of URLs each crawl attempts to archive, including submitted URLs and links discovered while crawling.",
    )
    CRAWL_MAX_SIZE: int = Field(default=100_000_000_000, description="Maximum total capture size in bytes (0 = unlimited).")
    CRAWL_TIMEOUT: int = Field(default=24 * 60 * 60, description="Maximum total crawl runtime in seconds (0 = unlimited).")
    CRAWL_MAX_CONCURRENT_SNAPSHOTS: int = Field(
        default=2,
        ge=0,
        description="Automatic concurrency based on available resources (0), or an explicit per-crawl ceiling.",
    )
    SNAPSHOT_MAX_SIZE: int = Field(default=3_000_000_000, description="Maximum size per snapshot in bytes (0 = unlimited).")

    RESOLUTION: str = Field(default="1440,2000")
    CHECK_SSL_VALIDITY: bool = Field(default=True, json_schema_extra={"x-advanced": True})
    USER_AGENT: str = Field(
        default="",
        description="HTTP user agent override. Empty uses the identity detected from Chrome during browser setup.",
    )
    COOKIES_FILE: Path | None = Field(default=None, json_schema_extra={"scope": _SCOPE_CRAWL_EXECUTION})
    AUTH_STORAGE_FILE: Path | None = Field(default=None, json_schema_extra={"scope": _SCOPE_CRAWL_EXECUTION})

    @field_validator("COOKIES_FILE", "AUTH_STORAGE_FILE", mode="before")
    @classmethod
    def empty_cookie_file_is_unset(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    URL_DENYLIST: str = Field(
        default=(
            r"\.(css|otf|ttf|woff|woff2|gstatic\.com|googleapis\.com/css)(\?.*)?$"
            r"|^https?://news\.ycombinator\.com/(?:vote|hide)/?(?:[?#]|$)"
        ),
        alias="URL_BLACKLIST",
    )
    URL_ALLOWLIST: str | None = Field(default=None, alias="URL_WHITELIST")

    DEFAULT_PERSONA: str = Field(default="Default", json_schema_extra={"scope": _SCOPE_CRAWL_EXECUTION})
    PERMISSIONS: str = Field(
        default="public",
        description="Snapshot visibility: public lists and serves content, unlisted serves direct links only, private requires admin login.",
    )
    DELETE_AFTER: str = Field(
        default="0",
        description=(
            "Automatically delete Crawl, Snapshot, ArchiveResult, and Process rows after this duration. "
            "Use 0, '', or None to disable. Allowed units: h/hr/hour, d/day, w/week, mo/month, y/year; "
            "minimum non-zero duration is 1h."
        ),
    )

    def warn_if_invalid(self) -> None:
        if int(self.TIMEOUT) < 5:
            rprint(f"[red][!] Warning: TIMEOUT is set too low! (currently set to TIMEOUT={self.TIMEOUT} seconds)[/red]", file=sys.stderr)
            rprint("    You must allow *at least* 5 seconds for indexing and archive methods to run successfully.", file=sys.stderr)
            rprint("    (Setting it to somewhere between 30 and 3000 seconds is recommended)", file=sys.stderr)
            rprint(file=sys.stderr)
            rprint("    If you want to make ArchiveBox run faster, disable specific archive methods instead:", file=sys.stderr)
            rprint("        https://github.com/ArchiveBox/ArchiveBox/wiki/Configuration#plugins", file=sys.stderr)
            rprint(file=sys.stderr)

    @field_validator("CHECK_SSL_VALIDITY", mode="after")
    def validate_check_ssl_validity(cls, v):
        """SIDE EFFECT: disable "you really shouldnt disable ssl" warnings emitted by requests"""
        if not v:
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        return v

    @field_validator("DELETE_AFTER", mode="before")
    @classmethod
    def validate_delete_after(cls, value):
        parse_delete_after(value)
        if value is None:
            return "0"
        return str(value).strip() or "0"

    @field_validator("PERMISSIONS", mode="before")
    @classmethod
    def validate_permissions(cls, value):
        normalized = str(value or "public").strip().lower()
        if normalized not in {"public", "unlisted", "private"}:
            raise ValueError("PERMISSIONS must be one of: public, unlisted, private.")
        return normalized

    @property
    def URL_ALLOWLIST_PTN(self) -> re.Pattern | None:
        return re.compile(self.URL_ALLOWLIST, CONSTANTS.ALLOWDENYLIST_REGEX_FLAGS) if self.URL_ALLOWLIST else None

    @property
    def URL_DENYLIST_PTN(self) -> re.Pattern:
        return re.compile(self.URL_DENYLIST, CONSTANTS.ALLOWDENYLIST_REGEX_FLAGS)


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


class SearchBackendConfig(BaseConfigSet):
    toml_section_header: str = "SEARCH_BACKEND_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    SEARCH_BACKEND_ENGINE: str = Field(default="sonic")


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
    enabled_inputs: list[tuple[str, frozenset[str]]] = []
    for key, prop in _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS).items():
        if not key.endswith("_ENABLED") or not isinstance(prop, Mapping):
            continue
        aliases = prop.get("x-aliases")
        input_names = {key, *(str(alias) for alias in aliases if str(alias).strip())} if isinstance(aliases, list) else {key}
        enabled_inputs.append((key, frozenset(input_names)))
    return tuple(enabled_inputs)


def _discover_plugin_config_schemas() -> PluginSchemaDocuments:
    from archivebox.plugins.discovery import get_plugin_config_resolver

    return get_plugin_config_resolver().schemas


def _plugin_config_properties(plugin_schemas: PluginSchemaDocuments) -> dict[str, dict[str, Any]]:
    properties: dict[str, dict[str, Any]] = {}
    for schema in plugin_schemas.values():
        schema_properties = schema.get("properties") or {}
        if isinstance(schema_properties, dict):
            properties.update(schema_properties)
    return properties


def _plugin_config_model(plugin_schemas: PluginSchemaDocuments) -> type[BaseModel]:
    # Core definitions win over plugin declarations of the same key. Exclude
    # those declarations before building the plugin model so inheritance can
    # reuse its remaining fields without rebuilding or overriding core fields.
    properties = {
        key: prop for key, prop in _plugin_config_properties(plugin_schemas).items() if key not in ArchiveBoxBaseConfig.model_fields
    }
    return build_config_model("ArchiveBoxPluginConfig", properties)


@lru_cache(maxsize=1)
def _archivebox_config_input_names() -> set[str]:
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
    allowed = (ArchiveBoxConfig._crawl_runtime_keys() | host_config_keys()) - {"PLUGINS", "SEARCH_BACKEND_ENGINE"}
    inputs = _archivebox_config_input_names()
    return {key: value for key, value in env.items() if key not in inputs or key in allowed}


class ArchiveBoxBaseConfig(
    ShellConfig,
    StorageConfig,
    GeneralConfig,
    ServerConfig,
    DatabaseConfig,
    ArchivingConfig,
    SearchBackendConfig,
    LDAPConfig,
    AllauthConfig,
):
    """Merged, typed ArchiveBox config.

    Core ArchiveBox fields are declared above. Plugin-owned fields are added to
    the concrete ArchiveBoxConfig model from plugin JSONSchema below, so
    ArchiveBox does not hardcode any individual plugin config names.
    """

    model_config = SettingsConfigDict(
        # Only the concrete model is validated. Compile its validator on first
        # use instead of also compiling this intermediate class and the source
        # settings subclass, whose fields are only inspected by the loaders.
        defer_build=True,
        env_prefix="",
        extra="ignore",
        validate_default=True,
        use_enum_values=True,
        arbitrary_types_allowed=True,
        populate_by_name=True,
    )

    computed_config_keys: ClassVar[tuple[str, ...]] = COMPUTED_CONFIG_KEYS

    @classmethod
    def _core_config_classes(cls) -> tuple[type[BaseConfigSet], ...]:
        return (
            ShellConfig,
            StorageConfig,
            GeneralConfig,
            ServerConfig,
            DatabaseConfig,
            ArchivingConfig,
            SearchBackendConfig,
            LDAPConfig,
            AllauthConfig,
        )

    @classmethod
    def _core_field_scope(cls, key: str) -> str | None:
        if key == "toml_section_header":
            return _SCOPE_SERVER
        for config_cls in cls._core_config_classes():
            field = config_cls.model_fields.get(key)
            if field is None:
                continue
            default_scope = str(config_cls.__private_attributes__["_scope"].default)
            extra = field.json_schema_extra
            if isinstance(extra, dict) and "scope" in extra:
                return str(extra["scope"])
            return default_scope
        if key in ArchiveBoxBaseConfig.model_fields:
            field = ArchiveBoxBaseConfig.model_fields[key]
            extra = field.json_schema_extra
            if isinstance(extra, dict) and "scope" in extra:
                return str(extra["scope"])
            return _SCOPE_SERVER
        return None

    @classmethod
    def scope_for_key(cls, key: str) -> str:
        if key in host_config_keys():
            return _SCOPE_SERVER
        return cls._scope_by_key().get(key, _SCOPE_CRAWL_EXECUTION if key.endswith("_BINARY") else _SCOPE_SERVER)

    @classmethod
    @lru_cache(maxsize=1)
    def _scope_by_key(cls) -> dict[str, str]:
        # Config projection needs every field's scope at startup. Walk the
        # plugin schemas once instead of rescanning the entire catalog for
        # each of hundreds of fields. Explicit plugin scopes still win over
        # core defaults, and the first explicit declaration retains precedence.
        declared: dict[str, str] = {}
        enabled: set[str] = set()
        plugin_keys: set[str] = set()
        for plugin_name, schema in PLUGIN_CONFIG_SCHEMAS.items():
            for key, prop in (schema.get("properties") or {}).items():
                plugin_keys.add(key)
                if isinstance(prop, Mapping) and prop.get("x-scope"):
                    declared.setdefault(key, str(prop["x-scope"]))
                if key == f"{str(plugin_name).upper()}_ENABLED":
                    enabled.add(key)
        scopes = {}
        for key in cls.model_fields.keys() | plugin_keys:
            if key in host_config_keys():
                scope = _SCOPE_SERVER
            elif key in declared:
                scope = declared[key]
            elif key in enabled or key.endswith("_BINARY"):
                scope = _SCOPE_CRAWL_EXECUTION
            else:
                scope = cls._core_field_scope(key) or (_SCOPE_CRAWL_FROZEN if key in plugin_keys else _SCOPE_SERVER)
            scopes[key] = scope
        return scopes

    @classmethod
    @lru_cache(maxsize=1)
    def _crawl_frozen_keys(cls) -> frozenset[str]:
        return frozenset(key for key, scope in cls._scope_by_key().items() if scope == _SCOPE_CRAWL_FROZEN)

    @classmethod
    @lru_cache(maxsize=1)
    def _crawl_runtime_keys(cls) -> frozenset[str]:
        return frozenset(key for key, scope in cls._scope_by_key().items() if scope in {_SCOPE_CRAWL_FROZEN, _SCOPE_CRAWL_EXECUTION})

    @classmethod
    @lru_cache(maxsize=1)
    def runtime_derived_config_keys(cls) -> frozenset[str]:
        runtime_derived_keys = {
            "ABX_INSTALL_CACHE",
            "ACTIVE_PERSONA",
            "CRAWL_DIR",
            "DEFAULT_PERSONA",
            "EXTRA_CONTEXT",
            "PERSONAS_DIR",
            "SNAP_DIR",
        }
        return frozenset(
            key for key, scope in cls._scope_by_key().items() if scope == _SCOPE_CRAWL_EXECUTION and key in runtime_derived_keys
        )

    def _scoped_config(self, *, include_execution: bool) -> dict[str, Any]:
        # Hooks retain effective host values without treating them as crawl settings.
        keys = (type(self)._crawl_runtime_keys() | host_config_keys()) if include_execution else type(self)._crawl_frozen_keys()
        payload = self.model_dump(mode="json")
        return {key: payload[key] for key in keys if payload.get(key, None) is not None}

    def for_crawl(self) -> dict[str, Any]:
        """Config scoped to crawl execution, without runtime object overlays."""
        config = self._scoped_config(include_execution=True)
        for key in type(self).runtime_derived_config_keys():
            config.pop(key, None)
        return config

    def for_crawl_frozen(self) -> dict[str, Any]:
        """Config safe to persist permanently on Crawl.config."""
        return self._scoped_config(include_execution=False)

    def for_crawl_runtime(
        self,
        *,
        crawl: Any = None,
        snapshot: Any = None,
        persona: Any = None,
        runtime_overrides: Mapping[str, Any] | None = None,
        extra_context: Mapping[str, Any] | None = None,
        crawl_output_dir: Any = None,
        snapshot_output_dir: Any = None,
    ) -> dict[str, Any]:
        """Config payload safe to pass to crawl/snapshot hook execution."""
        config = self.for_crawl()
        config["DATA_DIR"] = str(CONSTANTS.DATA_DIR)
        scope_by_key = type(self)._scope_by_key()
        if persona is not None:
            for key, value in persona.get_derived_config().items():
                if scope_by_key.get(key) == _SCOPE_CRAWL_EXECUTION:
                    config[key] = value

        if crawl is not None:
            config["CRAWL_DIR"] = str(crawl_output_dir if crawl_output_dir is not None else crawl.output_dir)

        if snapshot is not None:
            config["SNAP_DIR"] = str(snapshot_output_dir if snapshot_output_dir is not None else snapshot.output_dir)

        if runtime_overrides:
            config.update(normalize_runtime_config(runtime_overrides, exclude_keys=host_config_keys(), json_safe=False))

        _resolve_cookie_file_paths(config)

        if extra_context:
            context: dict[str, Any] = {}
            if config.get("EXTRA_CONTEXT"):
                parsed_extra_context = json.loads(str(config["EXTRA_CONTEXT"]))
                if not isinstance(parsed_extra_context, dict):
                    raise TypeError("EXTRA_CONTEXT must decode to an object")
                context = parsed_extra_context
            context.update(dict(extra_context))
            config["EXTRA_CONTEXT"] = json.dumps(context, separators=(",", ":"), sort_keys=True)

        return filter_crawl_env(config)

    @model_validator(mode="after")
    def resolve_runtime_paths(self):
        lib_dir = self.ABXPKG_LIB_DIR.expanduser()
        if not lib_dir.is_absolute():
            lib_dir = CONSTANTS.DATA_DIR / lib_dir
        self.ABXPKG_LIB_DIR = lib_dir.resolve()

        cookie_paths = {key: getattr(self, key) for key in type(self).model_fields if _is_cookie_file_config_key(key)}
        for key, value in _resolve_cookie_file_paths(cookie_paths).items():
            if key in {"COOKIES_FILE", "AUTH_STORAGE_FILE"}:
                setattr(self, key, Path(value) if value else None)
            else:
                setattr(self, key, value)

        return self

    @model_validator(mode="after")
    def derive_plugin_enabled_config(self):
        self._derive_plugin_enabled_config(respect_current_enabled=False)
        return self

    def _derive_plugin_enabled_config(self, *, respect_current_enabled: bool) -> None:
        plugin_names = parse_plugin_selection(self.PLUGINS)
        enabled_config_keys = _plugin_enabled_config_keys()
        disabled_plugins = []
        if respect_current_enabled:
            disabled_plugins = [plugin_name for plugin_name, enabled_key in enabled_config_keys.items() if not getattr(self, enabled_key)]
        selected_plugin_roots = plugin_names
        if selected_plugin_roots:
            from archivebox.plugins.discovery import get_plugin_catalog

            selected_plugins = set(
                get_plugin_catalog().select(
                    sorted(selected_plugin_roots),
                    disabled_names=disabled_plugins,
                ),
            )
        else:
            selected_plugins = set()
        search_backend = self.SEARCH_BACKEND_ENGINE.strip().lower()
        if search_backend and plugin_names != []:
            selected_plugins.add(f"search_backend_{search_backend}")
        if respect_current_enabled:
            selected_plugins.difference_update(disabled_plugins)
        for plugin_name, enabled_key in enabled_config_keys.items():
            if plugin_name in SYSTEM_PLUGIN_NAMES:
                # Keep system search flags independent of the crawl extractor
                # selection. The configured backend still supplies its default.
                if plugin_name == f"search_backend_{search_backend}" and plugin_name in selected_plugins:
                    setattr(self, enabled_key, True)
                continue
            if plugin_names is not None or plugin_name in selected_plugins:
                setattr(self, enabled_key, plugin_name in selected_plugins)


def _build_archivebox_config_model(plugin_schemas: PluginSchemaDocuments) -> type[ArchiveBoxBaseConfig]:
    # Inherit the already typed plugin fields instead of asking Pydantic to
    # reconstruct hundreds of FieldInfo objects from annotations a second time.
    # Pydantic collects bases in reverse order, so keep core fields first. Keep the core
    # config explicit too: plugin models enable assignment validation,
    # whereas runtime config has always validated when it is constructed.
    return cast(
        type[ArchiveBoxBaseConfig],
        create_model(
            "ArchiveBoxConfig",
            __base__=(_plugin_config_model(plugin_schemas), ArchiveBoxBaseConfig),
            __config__=SettingsConfigDict(**{**ArchiveBoxBaseConfig.model_config, "validate_assignment": False}),
            __module__=__name__,
        ),
    )


def _system_plugin_names(plugin_schemas: PluginSchemaDocuments) -> frozenset[str]:
    from archivebox.plugins.discovery import get_plugin_catalog

    catalog = get_plugin_catalog()
    # App-only plugins configure the running server. Chrome and other mixed
    # plugins still expose their extraction settings to each persona.
    return frozenset({"opencode"}) | frozenset(
        name
        for name, schema in plugin_schemas.items()
        if (schema.get("app_module") and not schema.get("importers") and not catalog[name].hooks)
        # Search configuration belongs to the collection. A crawl selector
        # must not silently disable its index and authorize a filesystem scan.
        or {"search", "flush"}.issubset(schema.get("commands", {}))
        or (schema.get("properties", {}).get(f"{name.upper()}_ENABLED") or {}).get("x-scope") == _SCOPE_SERVER
    )


PLUGIN_CONFIG_SCHEMAS = _discover_plugin_config_schemas()
SYSTEM_PLUGIN_NAMES = _system_plugin_names(PLUGIN_CONFIG_SCHEMAS)
ArchiveBoxConfig = _build_archivebox_config_model(PLUGIN_CONFIG_SCHEMAS)


def __getattr__(name: str):
    if name != "ArchiveBoxSourceSettings":
        raise AttributeError(name)
    # Keep the directly constructible BaseSettings API, but normal config reads
    # only need ArchiveBoxConfig's fields and source options. Building another
    # subclass copies every core/plugin field into an otherwise unused model.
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
_PLUGIN_CONFIG_VALUES: tuple[ConfigPayload, dict[str, str], dict[str, dict[str, Any]]] | None = None


def load_source_config(*, include_file: bool = True) -> ArchiveBoxBaseConfig:
    """Return the same config ``ArchiveBoxSourceSettings()`` loads, with less repeated work.

    ``BaseSettings.__init__`` re-derives the env names, aliases and JSON-complexity of
    every core and plugin field on each call, which made it the bulk of every
    ``get_config()``. The env source's output depends only on the environment snapshot
    it captured, so it is reused while that snapshot is unchanged; ArchiveBox.conf is
    re-read every call, and defaults and validators still run every call.
    """
    global _ENV_SOURCE_VALUES
    # Pydantic's source readers inspect only model_fields and model_config;
    # they don't construct BaseSettings or call its source-loading machinery.
    source_model = cast(type[BaseSettings], ArchiveBoxConfig)
    env_source = EnvSettingsSource(source_model)
    env_values = _ENV_SOURCE_VALUES
    if env_values is None or env_values[0] != env_source.env_vars:
        env_values = _ENV_SOURCE_VALUES = (env_source.env_vars, env_source())
    # Same sources, precedence and nested-dict merge as settings_customise_sources():
    # env over ArchiveBox.conf. Copy so validation can never alias the reused env values.
    file_values = IniConfigSettingsSource(source_model)() if include_file else {}
    values = deep_update(file_values, copy.deepcopy(env_values[1]))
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
    metadata: dict[str, dict[str, Any]] = {}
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
            "section": find_config_section(key),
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


def find_config_section(key: str) -> str:
    from archivebox.config import CONSTANTS_CONFIG

    if key in CONSTANTS_CONFIG:
        return "CONSTANT"
    # Sections describe the schema, not today's settings. Resolving source
    # config per field made cold admin forms take seconds and hid their edit
    # options when an unrelated live value was invalid.
    for config_cls in ArchiveBoxConfig._core_config_classes():
        if key in config_cls.model_fields:
            return str(config_cls.model_fields["toml_section_header"].default)
    if key in _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS):
        return "PLUGINS"
    return "DYNAMIC"


def find_config_default(key: str) -> str:
    from archivebox.config import CONSTANTS_CONFIG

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
    field = ArchiveBoxConfig.model_fields.get(key)
    if field is None:
        return "str"
    annotation = field.annotation
    try:
        return annotation.__name__
    except AttributeError:
        return str(annotation)


def find_config_type(key: str) -> str:
    return config_field_type(key)


def _config_source_inputs(machine: Any, merged_config: Mapping[str, Any]) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    from archivebox.machine.models import _sanitize_machine_config

    machine_config = _sanitize_machine_config(machine.config, lib_dir=merged_config.get("ABXPKG_LIB_DIR")) if machine is not None else {}
    return (
        ("Machine", normalize_runtime_config(machine_config, exclude_runtime_derived=True, json_safe=False)),
        ("Environment", _normalize_legacy_archivedotorg_config({key.upper(): value for key, value in os.environ.items()})),
        ("File", _normalize_legacy_archivedotorg_config(BaseConfigSet.load_from_file(CONSTANTS.CONFIG_FILE))),
    )


def find_config_source(
    key: str,
    merged_config: Mapping[str, Any],
    *,
    machine: Any = None,
    source_inputs: tuple[tuple[str, Mapping[str, Any]], ...] | None = None,
    plugin_properties: Mapping[str, dict[str, Any]] | None = None,
) -> str:
    """Classify current-machine inputs; values remain owned by get_config()."""
    if source_inputs is None:
        if machine is None:
            from archivebox.machine.models import Machine

            machine = Machine.current_readonly()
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
        # Plugin resolution chooses the canonical input before its aliases.
        for input_name in input_names:
            for source, inputs in source_inputs:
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
    if machine is None:
        from archivebox.machine.models import Machine

        machine = Machine.current_readonly()
    values = get_config(machine=machine).model_dump(mode="json")
    source_inputs = _config_source_inputs(machine, values)
    # Source labels all look up the same aliases and fallbacks. Flatten the
    # schema once for the form instead of rebuilding it for every field.
    plugin_properties = _plugin_config_properties(PLUGIN_CONFIG_SCHEMAS)
    return {
        key: {"value": value, "source": find_config_source(key, values, source_inputs=source_inputs, plugin_properties=plugin_properties)}
        for key, value in values.items()
    }


def get_request_config(request: Any, *, resolve_plugins: bool = False) -> ArchiveBoxBaseConfig:
    """Return the per-request ArchiveBox config, upgrading to plugin resolution if needed."""
    request_state = request.__dict__
    request_config = request_state.get("archivebox_config")
    request_config_resolves_plugins = bool(request_state.get("_archivebox_config_resolves_plugins", False))
    if request_config is None or (resolve_plugins and not request_config_resolves_plugins):
        from django.apps import apps
        from django.conf import settings
        from django.db import DatabaseError

        if "_archivebox_config_machine" not in request_state:
            machine = None
            try:
                if apps.ready:
                    from archivebox.machine.models import Machine

                    machine = Machine.current_readonly()
            except (DatabaseError, ImportError, RuntimeError, TypeError, ValueError):
                pass
            # Core and plugin resolution share one committed config per request.
            # The next request reads fresh DB state, independent of the file mirror.
            request._archivebox_config_machine = machine
        machine = request._archivebox_config_machine
        request_config = get_config(
            base_config=settings.CONFIG,
            machine=machine,
            include_machine=machine is not None,
            resolve_plugins=resolve_plugins,
        )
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
    base_config: ArchiveBoxBaseConfig | Mapping[str, object] | None = None,
    persona: Any = None,
    crawl: Any = None,
    snapshot: Any = None,
    machine: Any = None,
    include_machine: bool = True,
    resolve_plugins: bool = True,
    redact_sensitive: bool = False,
    include_file: bool = True,
) -> ArchiveBoxBaseConfig:
    """
    Get merged config from all sources.

    Defaults are hydrated by pydantic from core/plugin defaults,
    ArchiveBox.conf, and environment variables. Persisted Machine/Persona
    values then apply for live crawl-execution scope, while Crawl/Snapshot
    rows apply their frozen crawl-scope values. Explicit overrides win last.

    Crawl-execution config is not persisted on Crawl.config. It is rederived
    from current Machine/Persona state and hydrated process defaults each time.
    Set include_file=False and include_machine=False for the inherited process
    defaults after removing a machine override and its mirrored file entry.
    """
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

                machine = Machine.current_readonly()
            except (DatabaseError, ImportError, RuntimeError, TypeError, ValueError):
                machine = None

    if persona is None and crawl is not None:
        persona = crawl.resolve_persona()

    config_data: ConfigPayload = dict(defaults or {})
    config_data["PERSONAS_DIR"] = str(CONSTANTS.PERSONAS_DIR)
    base_config_payload: ConfigPayload = {}
    file_config: dict[str, Any] | None = None if include_file else {}
    base_config_model = load_source_config(include_file=include_file) if base_config is None else None

    if crawl_config_base:
        assert base_config_model is not None
        config_data.update(
            normalize_runtime_config(base_config_model.model_dump(mode="json"), exclude_runtime_derived=True, json_safe=False),
        )
        config_data.update(frozen_config)
    elif base_config is not None:
        if isinstance(base_config, ArchiveBoxBaseConfig):
            base_config_payload.update(base_config.model_dump(mode="json"))
        else:
            base_config_payload.update(dict(base_config))
        config_data.update(normalize_runtime_config(base_config_payload, exclude_runtime_derived=True, json_safe=False))
    else:
        assert base_config_model is not None
        config_data.update(
            normalize_runtime_config(base_config_model.model_dump(mode="json"), exclude_runtime_derived=True, json_safe=False),
        )
        if file_config is None:
            file_config = BaseConfigSet.load_from_file(CONSTANTS.CONFIG_FILE)
        legacy_config = {**file_config, **os.environ}
        if "SAVE_ARCHIVE_DOT_ORG" in legacy_config and "SAVE_ARCHIVE_DOT_ORG" not in _WARNED_CONFIG_TYPOS:
            rprint(
                "[!] SAVE_ARCHIVE_DOT_ORG is deprecated; use ARCHIVEDOTORG_ENABLED instead.",
                file=sys.stderr,
                markup=False,
            )
            _WARNED_CONFIG_TYPOS.add("SAVE_ARCHIVE_DOT_ORG")
        legacy_permissions = permissions_from_legacy_public_flags(legacy_config)
        if legacy_permissions:
            config_data["PERMISSIONS"] = legacy_permissions
        if not str(config_data.get("BASE_URL") or "").strip():
            legacy_base_url = base_url_from_legacy_server_config(legacy_config)
            if legacy_base_url:
                config_data["BASE_URL"] = legacy_base_url

    scope_overrides: ConfigPayload = {}

    if include_machine and machine is not None and machine.config:
        machine_config = machine.config
        if resolve_plugins:
            from archivebox.machine.models import _sanitize_machine_config

            machine_config = _sanitize_machine_config(machine_config, lib_dir=config_data.get("ABXPKG_LIB_DIR"))

        scope_overrides.update(
            normalize_runtime_config(
                machine_config,
                only_crawl_execution=crawl_config_base,
                exclude_runtime_derived=True,
                exclude_keys=RUNTIME_REPORTING_CONFIG_KEYS,
                json_safe=False,
            ),
        )
        if crawl_config_base:
            # These stay live like execution settings but are solely Machine-owned.
            scope_overrides.update({key: machine_config[key] for key in machine_only_config_keys() if machine_config.get(key) is not None})

    if persona is not None:
        persona_config = normalize_runtime_config(
            persona.get_derived_config(),
            exclude_runtime_derived=not crawl_config_base,
            exclude_keys=host_config_keys(),
            json_safe=False,
        )
        if crawl_config_base:
            scope_by_key = ArchiveBoxConfig._scope_by_key()
            crawl_keys = set(dict(crawl.config or {}))
            persona_config = {
                key: value
                for key, value in persona_config.items()
                if scope_by_key.get(key) == _SCOPE_CRAWL_EXECUTION or key not in crawl_keys
            }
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

    archivebox_scope_overrides = {key: value for key, value in scope_overrides.items() if key in _archivebox_config_input_names()}
    config_data.update(archivebox_scope_overrides)

    explicit_plugin_enabled_keys: set[str] = set()
    if resolve_plugins:
        plugin_global_config = {key: str(value) if isinstance(value, Path) else value for key, value in config_data.items()}
        crawl_selected_plugins = crawl_config_base and parse_plugin_selection(dict(crawl.config or {}).get("PLUGINS")) is not None
        # A frozen crawl-level PLUGINS selector is the exact extractor set for
        # this crawl. Env/file *_ENABLED values are ambient defaults and must
        # not be re-applied after validation, or a later process env can change
        # which hooks an already-queued crawl runs.
        env_enabled = _explicit_plugin_enabled_keys(os.environ)
        explicit_plugin_enabled_keys.update(env_enabled & machine_only_config_keys() if crawl_selected_plugins else env_enabled)
        explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(scope_overrides))
        plugin_user_config = _plugin_user_config(
            {
                **_plugin_input_config(os.environ),
                **_plugin_input_config(scope_overrides),
            },
        )
        if not crawl_config_base:
            if file_config is None:
                file_config = BaseConfigSet.load_from_file(CONSTANTS.CONFIG_FILE)
            explicit_plugin_enabled_keys.update(_explicit_plugin_enabled_keys(file_config))
            plugin_user_config = {
                **_plugin_user_config(_plugin_input_config(file_config)),
                **plugin_user_config,
            }
        from archivebox.plugins.discovery import get_plugin_config_resolver

        # Resolve the shared fallback/alias graph once for identical inputs.
        # Startup and each HTTP request read the same Machine/INI/env settings
        # repeatedly. Core-only explicit inputs (e.g. the DB signing-key mirror)
        # cannot affect plugin resolution and must not invalidate these results.
        # Keep all global values: plugin strings can interpolate core settings.
        # Compare values, not timestamps or identities, so live
        # edits still take effect immediately. Keep only the last result and
        # copy both inputs and outputs to isolate mutable plugin config values.
        resolved = _PLUGIN_CONFIG_VALUES
        if resolved is None or resolved[0] != plugin_global_config or resolved[1] != plugin_user_config:
            sections = get_plugin_config_resolver().resolve(
                global_config=plugin_global_config,
                user_config=plugin_user_config,
                environ={},
            )
            resolved = _PLUGIN_CONFIG_VALUES = (copy.deepcopy(plugin_global_config), copy.deepcopy(plugin_user_config), sections)
        plugin_sections = copy.deepcopy(resolved[2])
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
        if crawl_selected_plugins:
            # Crawl PLUGINS is a frozen selector. Drop ambient enable flags from
            # env/file/defaults before model validation so the selected plugin
            # set is derived from the crawl, not from the worker process that
            # happens to resume it.
            for enabled_key in _plugin_enabled_config_keys().values():
                if enabled_key not in machine_only_config_keys():
                    config_data.pop(enabled_key, None)

    config_data = decode_config_inputs(ArchiveBoxConfig, config_data)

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


def get_all_configs() -> dict[str, BaseConfigSet]:
    """Get all config section objects as a dictionary."""
    resolved = load_source_config().model_dump(mode="json")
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
