"""Match the same preset keys as the browser extension in multiline URL rules."""

import hashlib
import json
import re
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit


@cache
def url_presets():
    # Load the shared catalog once, only for crawls that opt into a preset.
    data = json.loads((Path(__file__).parent.parent / "templates/static/url-presets.json").read_text(encoding="utf-8"))
    for preset in data["urlPresets"].values():
        for rule in preset["rules"]:
            rule["hosts"] = frozenset(rule["hosts"])
            if route := rule.get("route"):
                rule["route"] = re.compile(route["source"], re.ASCII | (re.I if "i" in route["flags"] else 0))
    return data["urlPresets"], frozenset(data["google"])


def matches_url_preset(url: str, key: str) -> bool:
    presets, google = url_presets()
    if key not in presets:
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        host = parts.hostname.removesuffix(".").encode("idna").decode("ascii")
    except ValueError:
        return False
    # Only normalize known regional Google sites, never a lookalike suffix.
    service, _, base = host.partition(".")
    if base in google:
        host = f"{service}.google.com"
    route = (parts.path or "/") + ("?" + parts.query if parts.query else "") + ("#" + parts.fragment if parts.fragment else "")
    for rule in presets[key]["rules"]:
        if rule.get("route") and not rule["route"].search(route):
            continue
        hosts = rule["hosts"]
        if not hosts:
            return True
        # Walk host suffixes, not the thousands of sites in a preset. Never
        # treat a digest as a literal host or retain a cache of visited sites.
        suffix = host
        while suffix:
            if suffix in hosts and not re.fullmatch("[0-9a-f]{64}", suffix):
                return True
            if rule["hasHashes"] and hashlib.sha256(suffix.encode()).hexdigest() in hosts:
                return True
            if not rule["subdomains"]:
                break
            suffix = suffix.partition(".")[2]
    return False
