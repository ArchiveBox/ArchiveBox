"""Match the same preset keys as the browser extension in multiline URL rules."""

import json
from functools import cache
from pathlib import Path

from django_url_rules.filters import compile_url_presets


@cache
def url_presets():
    # Share one catalog between initialization, validation and crawl matching.
    data = json.loads((Path(__file__).parent.parent / "templates/static/url-presets.json").read_text(encoding="utf-8"))
    compile_url_presets(data["urlPresets"])
    data["google"] = frozenset(data["google"])
    return data


def default_url_exclusions() -> str:
    return "\n".join(f"preset:{key}" for key in url_presets()["defaultExclusions"])


def normalize_preset_host(host: str) -> str:
    # Only normalize known regional Google sites, never a lookalike suffix.
    service, _, base = host.partition(".")
    return f"{service}.google.com" if base in url_presets()["google"] else host
