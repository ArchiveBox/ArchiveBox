"""Pydantic-backed config loading for ArchiveBox."""

__package__ = "archivebox.config"

import json
import time
from collections.abc import Mapping
from configparser import ConfigParser
from functools import cache
from pathlib import Path
from typing import Any, ClassVar, cast

from pydantic import BaseModel
from pydantic_settings import BaseSettings, EnvSettingsSource, PydanticBaseSettingsSource, SettingsConfigDict, SettingsError

RUNTIME_REPORTING_CONFIG_KEYS = frozenset(
    {"IS_TTY", "IN_DOCKER", "IN_QEMU", "ANSI", "ABX_RUNTIME", "CACHE_CANDIDATES", "PLUGIN_CACHE_DIR", "DATA_DIR"},
)

COMPUTED_CONFIG_KEYS = (
    "TERM_WIDTH",
    "COMMIT_HASH",
    "BUILD_TIME",
    "USES_SUBDOMAIN_ROUTING",
    "ENABLES_FULL_JS_REPLAY",
    "CONTROL_PLANE_ENABLED",
    "BLOCK_UNSAFE_METHODS",
    "SHOULD_NEUTER_RISKY_REPLAY",
    "IS_UNSAFE_MODE",
    "IS_DANGEROUS_MODE",
    "IS_LOWER_SECURITY_MODE",
    "URL_ALLOWLIST_PTN",
    "URL_DENYLIST_PTN",
)


class CaseConfigParser(ConfigParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Values are literal: "%" is common in yt-dlp templates, LDAP filters and URL escapes.
        kwargs["interpolation"] = None
        super().__init__(*args, **kwargs)

    def optionxform(self, optionstr: str) -> str:
        return optionstr


_PARSED_INI_CONFIG: tuple[Path, str, dict[str, Any], tuple[int, ...], float] | None = None


def read_ini_config(config_path: str | Path) -> dict[str, Any]:
    """Read and flatten an ArchiveBox INI config file."""
    global _PARSED_INI_CONFIG
    config_path = Path(config_path)
    parsed = _PARSED_INI_CONFIG
    now = time.monotonic()
    try:
        stat = config_path.stat()
        identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        # A request often loads the same file several times. Avoid reopening it
        # while its identity and timestamps agree; ctime catches edits that
        # preserve size/mtime. Re-read at least once a second as well, so coarse
        # filesystem timestamps cannot leave manual edits cached indefinitely.
        if parsed is not None and parsed[0] == config_path and parsed[3] == identity and now - parsed[4] < 1:
            return dict(parsed[2])
        # Same text decoding as ConfigParser.read(), which also treats unreadable files as absent.
        config_text = config_path.read_text()
    except OSError:
        return {}
    # Only changed content needs parsing, including rapid same-sized edits.
    if parsed is None or parsed[0] != config_path or parsed[1] != config_text:
        parser = CaseConfigParser()
        parser.read_string(config_text, source=str(config_path))
        flattened = {key.upper(): value for section in parser.sections() for key, value in parser.items(section)}
    else:
        flattened = parsed[2]
    parsed = _PARSED_INI_CONFIG = (config_path, config_text, flattened, identity, now)
    return dict(parsed[2])


def _read_env_values(source: EnvSettingsSource) -> dict[str, Any]:
    # ArchiveBox uses flat case-insensitive keys. Keep Pydantic's alias
    # precedence and value decoding, but skip inspecting annotations for
    # hundreds of absent plugin settings on each new environment snapshot.
    values = {}
    for name, field in source.settings_cls.model_fields.items():
        alias = field.validation_alias
        if name.lower() not in source.env_vars and (alias is None or (isinstance(alias, str) and alias.lower() not in source.env_vars)):
            continue
        raw, key, complex_value = source.get_field_value(field, name)
        if raw is None:
            continue
        try:
            values[key] = source.prepare_field_value(name, field, raw, complex_value)
        except ValueError as error:
            raise SettingsError(f'error parsing value for field "{name}" from source "EnvSettingsSource"') from error
    return values


class IniConfigSettingsSource(PydanticBaseSettingsSource):
    """
    Custom settings source that reads from ArchiveBox.conf (INI format).
    Flattens all sections into a single namespace.
    """

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        config_vals = self._load_config_file()
        field_value = config_vals.get(field_name.upper())
        # Mark complex-typed fields (``dict``/``list``) so the parent
        # ``prepare_field_value`` JSON-decodes the INI string before pydantic
        # validates against the dict/list annotation. Without this, e.g.
        # ``ABX_INSTALL_CACHE`` arrives as a raw JSON string and pydantic
        # rejects it with ``Input should be a valid dictionary``.
        value_is_complex = bool(field_value is not None and self.field_is_complex(field))
        return field_value, field_name, value_is_complex

    def __call__(self) -> dict[str, Any]:
        values = {key: value for key, value in self._load_config_file().items() if key not in RUNTIME_REPORTING_CONFIG_KEYS}
        # Merge both spellings under one key before Pydantic applies source
        # priority. Otherwise a file alias can shadow a canonical env name.
        for key, field in self.settings_cls.model_fields.items():
            if field.alias and field.alias in values:
                values[key] = values.pop(field.alias)
        return decode_config_inputs(self.settings_cls, values)

    def _load_config_file(self) -> dict[str, Any]:
        try:
            from archivebox.config.constants import CONSTANTS

            config_path = CONSTANTS.CONFIG_FILE
        except ImportError:
            return {}

        return read_ini_config(config_path)


@cache
def _config_decoder(settings_cls: type[BaseModel]) -> tuple[IniConfigSettingsSource, frozenset[str]]:
    """Return a JSON decoder and the dict/list-typed field names for a config model.

    Both depend only on the class's fields, which are fixed once the model is built,
    yet building the source and classifying every annotation cost more than the
    decoding itself on each get_config() call.
    """
    # Decoding uses only BaseModel.model_fields/model_config, not source loading.
    decoder = IniConfigSettingsSource(cast(type[BaseSettings], settings_cls))
    complex_fields = frozenset(name for name, field in settings_cls.model_fields.items() if decoder.field_is_complex(field))
    return decoder, complex_fields


def decode_config_inputs(
    settings_cls: type[BaseModel],
    config: Mapping[str, Any],
    *,
    decode_unknown_json: bool = False,
) -> dict[str, Any]:
    """Decode string-only config values once at the boundary to typed config."""
    decoder, complex_fields = _config_decoder(settings_cls)
    decoded: dict[str, Any] = dict(config)
    for source_key, raw in list(decoded.items()):
        if not isinstance(raw, str) or not raw:
            continue
        field_name = source_key if source_key in settings_cls.model_fields else source_key.upper()
        field = settings_cls.model_fields.get(field_name)
        if field is None:
            if decode_unknown_json and raw[:1] in ("{", "["):
                try:
                    decoded[source_key] = json.loads(raw)
                except (TypeError, ValueError):
                    pass
            continue
        if field_name in complex_fields:
            decoded[field_name] = decoder.prepare_field_value(field_name, field, raw, True)
            if source_key != field_name:
                decoded.pop(source_key, None)
    return decoded


class BaseConfigSet(BaseModel):
    """
    Pure typed runtime model for config sections.

    Source-loading subclasses combine this model with ``BaseSettings`` and load:
    1. Environment variables
    2. ArchiveBox.conf file (INI format, flattened)
    3. Default values

    Subclasses define fields with defaults and types:

        class ShellConfig(BaseConfigSet):
            DEBUG: bool = Field(default=False)
            USE_COLOR: bool = Field(default=True)
    """

    model_config = SettingsConfigDict(
        # Most sections only supply fields to ArchiveBoxConfig. Compile a
        # section's validator only when someone actually instantiates it;
        # the merged model still validates every field and default normally.
        defer_build=True,
        env_prefix="",
        extra="ignore",
        validate_default=True,
        populate_by_name=True,
    )
    computed_config_keys: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """
        Define the order of settings sources (first = highest priority).
        """
        from pydantic_settings import InitSettingsSource

        from .common import _environment_config

        # Use the same decoded environment as get_config. InitSettingsSource
        # maps canonical names to the same aliases used by constructor kwargs,
        # so Pydantic cannot prefer a saved alias over an explicit env value.
        return (
            InitSettingsSource(settings_cls, init_kwargs=_environment_config()),
            init_settings,
            IniConfigSettingsSource(settings_cls),  # 3. ArchiveBox.conf file
            # dotenv_settings,       # Skip .env files
            # file_secret_settings,  # Skip secrets files
        )

    @classmethod
    def load_from_file(cls, config_path: Path) -> dict[str, str]:
        """Load config values from INI file."""
        return read_ini_config(config_path)

    def __getitem__(self, key: str) -> Any:
        if key in type(self).model_fields:
            return getattr(self, key)
        if self.__pydantic_extra__ and key in self.__pydantic_extra__:
            return self.__pydantic_extra__[key]
        if key in self.computed_config_keys:
            return getattr(self, key)
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in type(self).model_fields:
            object.__setattr__(self, key, value)
            return
        if key in self.computed_config_keys:
            raise KeyError(f"{key} is computed and cannot be set")
        if self.model_config.get("extra") != "allow":
            raise KeyError(f"Unknown config key: {key}")
        extra = self.__pydantic_extra__
        if extra is None:
            extra = {}
            object.__setattr__(self, "__pydantic_extra__", extra)
        extra[key] = value

    def update(self, *args, **kwargs) -> None:
        values = dict(*args, **kwargs)
        for key, value in values.items():
            if key in self.computed_config_keys:
                continue
            self[key] = value

    def __contains__(self, key: str) -> bool:
        return (
            key in type(self).model_fields
            or bool(self.__pydantic_extra__ and key in self.__pydantic_extra__)
            or key in self.computed_config_keys
        )

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self else default

    def as_dict(self) -> dict[str, Any]:
        data = self.model_dump()
        for key in self.computed_config_keys:
            data[key] = getattr(self, key)
        return data

    def items(self):
        return self.as_dict().items()

    def keys(self):
        return self.as_dict().keys()

    def values(self):
        return self.as_dict().values()
