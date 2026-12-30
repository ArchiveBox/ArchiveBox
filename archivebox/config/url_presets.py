"""Match the same preset keys as the browser extension in multiline URL rules."""

import json
import re
from functools import cache
from pathlib import Path


@cache
def url_presets():
    # Share one catalog between initialization, validation and crawl matching.
    data = json.loads((Path(__file__).parent.parent / "templates/static/url-presets.json").read_text(encoding="utf-8"))
    for preset in data["urlPresets"].values():
        for rule in preset["rules"]:
            rule["hosts"] = frozenset(rule["hosts"])
            if route := rule.get("route"):
                rule["route"] = re.compile(route["source"], re.ASCII | (re.I if "i" in route["flags"] else 0))
    data["google"] = frozenset(data["google"])
    return data


def normalize_preset_host(host: str) -> str:
    # Only normalize known regional Google sites, never a lookalike suffix.
    service, _, base = host.partition(".")
    return f"{service}.google.com" if base in url_presets()["google"] else host
