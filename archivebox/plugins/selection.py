"""Shared capture-plugin selection syntax for form, config and runner."""

import json


class AllCapturePluginsDisabledError(ValueError):
    """Explicit overrides disabled every selected capture plugin."""


def parse_plugin_selection(value: object) -> list[str] | None:
    """An empty selection inherits the configured capture plugins."""
    if value is None:
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        value = raw.split(",")
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                value = parsed
    if not isinstance(value, (list, tuple, set)):
        value = [value]
    names = list(dict.fromkeys(str(plugin).strip().lower() for plugin in value if str(plugin).strip()))
    return names or None


def format_plugin_selection(names: list[str]) -> str:
    return ",".join(names)
