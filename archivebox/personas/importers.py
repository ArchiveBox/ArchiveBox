"""
Shared persona browser discovery/import helpers.

These helpers are used by both the CLI and the Django admin so Persona import
behavior stays consistent regardless of where it is triggered from.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import sqlite3
import time
from http.cookiejar import MozillaCookieJar
import subprocess
import tempfile
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from django.utils.html import format_html
from django.utils.safestring import SafeString

if TYPE_CHECKING:
    from archivebox.personas.models import Persona


BROWSER_LABELS = {
    "chrome": "Google Chrome",
    "chrome-beta": "Google Chrome Beta",
    "chromium": "Chromium",
    "brave": "Brave",
    "edge": "Microsoft Edge",
    "custom": "Custom Path",
    "persona": "Persona Template",
}

BROWSER_PROFILE_DIR_NAMES = (
    "Default",
    "Profile ",
    "Guest Profile",
)

PERSONA_PROFILE_DIR_CANDIDATES = (
    "chrome_profile",
    "chrome_user_data",
)


def _path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _path_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _iter_children(path: Path) -> list[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


@dataclass(frozen=True)
class PersonaImportSource:
    kind: str
    browser: str = "custom"
    source_name: str | None = None
    user_data_dir: Path | None = None
    profile_dir: str | None = None
    browser_binary: str | None = None
    cdp_url: str | None = None

    @property
    def browser_label(self) -> str:
        return BROWSER_LABELS.get(self.browser, self.browser.title())

    @property
    def profile_path(self) -> Path | None:
        if not self.user_data_dir or not self.profile_dir:
            return None
        return self.user_data_dir / self.profile_dir

    @property
    def display_label(self) -> str:
        if self.kind == "cdp":
            return self.cdp_url or "CDP URL"
        profile_suffix = f" / {self.profile_dir}" if self.profile_dir else ""
        source_prefix = f": {self.source_name}" if self.source_name else ""
        return f"{self.browser_label}{source_prefix}{profile_suffix}"

    @property
    def choice_value(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "browser": self.browser,
                "source_name": self.source_name or "",
                "user_data_dir": str(self.user_data_dir) if self.user_data_dir else "",
                "profile_dir": self.profile_dir or "",
                "browser_binary": self.browser_binary or "",
                "cdp_url": self.cdp_url or "",
            },
            sort_keys=True,
        )

    def as_choice_label(self) -> SafeString:
        path_str = str(self.profile_path or self.user_data_dir or self.cdp_url or "")
        binary_suffix = f"Using {self.browser_binary}" if self.browser_binary else "Chromium resolved by abxpkg"
        return format_html(
            '<span class="abx-profile-option"><strong>{}</strong><span class="abx-profile-option__meta">{}</span><code>{}</code></span>',
            self.display_label,
            binary_suffix,
            path_str,
        )

    @classmethod
    def from_choice_value(cls, value: str) -> PersonaImportSource:
        try:
            payload = json.loads(value)
        except json.JSONDecodeError as err:
            raise ValueError("Invalid discovered profile selection.") from err

        if payload.get("kind") != "browser-profile":
            raise ValueError("Invalid discovered profile selection.")

        user_data_dir = Path(str(payload.get("user_data_dir") or "")).expanduser()
        profile_dir = str(payload.get("profile_dir") or "").strip()
        browser = str(payload.get("browser") or "custom").strip().lower() or "custom"
        source_name = str(payload.get("source_name") or "").strip() or None
        browser_binary = str(payload.get("browser_binary") or "").strip() or None

        return resolve_browser_profile_source(
            browser=browser,
            source_name=source_name,
            user_data_dir=user_data_dir,
            profile_dir=profile_dir,
            browser_binary=browser_binary,
        )


@dataclass
class PersonaImportResult:
    source: PersonaImportSource
    profile_copied: bool = False
    cookies_imported: bool = False
    cookie_count: int = 0
    storage_captured: bool = False
    user_agent_imported: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def did_work(self) -> bool:
        return self.profile_copied or self.cookies_imported or self.storage_captured or self.user_agent_imported


def get_chrome_user_data_dir(*, beta: bool = False) -> Path | None:
    """Get the default Chrome user data directory for the current platform."""
    system = platform.system()
    home = Path.home()
    app_name = "Chrome Beta" if beta else "Chrome"

    if system == "Darwin":
        candidates = [
            home / "Library" / "Application Support" / "Google" / app_name,
        ]
    elif system == "Linux":
        candidates = (
            [home / ".config" / "google-chrome-beta"]
            if beta
            else [
                home / ".config" / "google-chrome",
                home / ".config" / "chrome",
            ]
        )
    elif system == "Windows":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates = [
            local_app_data / "Google" / app_name / "User Data",
        ]
    else:
        candidates = []

    for candidate in candidates:
        if candidate.exists() and _list_profile_names(candidate):
            return candidate

    return None


def get_chromium_user_data_dir() -> Path | None:
    """Select Chromium's own profile even when Google Chrome is installed."""
    home = Path.home()
    if platform.system() == "Darwin":
        candidates = [home / "Library/Application Support/Chromium"]
    elif platform.system() == "Windows":
        candidates = [Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local")) / "Chromium/User Data"]
    else:
        candidates = [
            Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "chromium",
            home / "snap/chromium/common/chromium",
        ]
    return next((path for path in candidates if path.is_dir() and _list_profile_names(path)), None)


def get_brave_user_data_dir() -> Path | None:
    """Get the default Brave user data directory for the current platform."""
    system = platform.system()
    home = Path.home()

    if system == "Darwin":
        candidates = [
            home / "Library" / "Application Support" / "BraveSoftware" / "Brave-Browser",
        ]
    elif system == "Linux":
        candidates = [
            home / ".config" / "BraveSoftware" / "Brave-Browser",
        ]
    elif system == "Windows":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates = [
            local_app_data / "BraveSoftware" / "Brave-Browser" / "User Data",
        ]
    else:
        candidates = []

    for candidate in candidates:
        if candidate.exists() and _list_profile_names(candidate):
            return candidate

    return None


def get_edge_user_data_dir() -> Path | None:
    """Get the default Edge user data directory for the current platform."""
    system = platform.system()
    home = Path.home()

    if system == "Darwin":
        candidates = [
            home / "Library" / "Application Support" / "Microsoft Edge",
        ]
    elif system == "Linux":
        candidates = [
            home / ".config" / "microsoft-edge",
            home / ".config" / "microsoft-edge-beta",
            home / ".config" / "microsoft-edge-dev",
        ]
    elif system == "Windows":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        candidates = [
            local_app_data / "Microsoft" / "Edge" / "User Data",
        ]
    else:
        candidates = []

    for candidate in candidates:
        if candidate.exists() and _list_profile_names(candidate):
            return candidate

    return None


BROWSER_PROFILE_FINDERS = {
    "chrome": get_chrome_user_data_dir,
    "chrome-beta": partial(get_chrome_user_data_dir, beta=True),
    "chromium": get_chromium_user_data_dir,
    "brave": get_brave_user_data_dir,
    "edge": get_edge_user_data_dir,
}

CHROMIUM_BROWSERS = tuple(BROWSER_PROFILE_FINDERS.keys())


NETSCAPE_COOKIE_HEADER = [
    "# Netscape HTTP Cookie File",
    "# https://curl.se/docs/http-cookies.html",
    "# This file was generated by ArchiveBox persona cookie extraction",
    "#",
    "# Format: domain\\tincludeSubdomains\\tpath\\tsecure\\texpiry\\tname\\tvalue",
    "",
]


def validate_persona_name(name: str) -> tuple[bool, str]:
    """Validate persona name to prevent path traversal."""
    if not name or not name.strip():
        return False, "Persona name cannot be empty"
    if "/" in name or "\\" in name:
        return False, "Persona name cannot contain path separators (/ or \\)"
    if ".." in name:
        return False, "Persona name cannot contain parent directory references (..)"
    if name.startswith("."):
        return False, "Persona name cannot start with a dot (.)"
    if "\x00" in name or "\n" in name or "\r" in name:
        return False, "Persona name contains invalid characters"
    return True, ""


def discover_local_browser_profiles() -> list[PersonaImportSource]:
    # The macOS companion exports with the host Keychain before creating personas.
    # Raw mounts alone cannot decrypt macOS cookies in the Linux container.
    if host_profiles := os.environ.get("ARCHIVEBOX_HOST_BROWSER_PROFILES"):
        host_templates = discover_persona_template_profiles(Path(host_profiles))
        host_names = {source.source_name for source in host_templates}
        return host_templates + [source for source in discover_persona_template_profiles() if source.source_name not in host_names]
    discovered: list[PersonaImportSource] = []

    for browser, finder in BROWSER_PROFILE_FINDERS.items():
        user_data_dir = finder()
        if not user_data_dir:
            continue

        for profile_dir in _list_profile_names(user_data_dir):
            try:
                discovered.append(
                    resolve_browser_profile_source(
                        browser=browser,
                        user_data_dir=user_data_dir,
                        profile_dir=profile_dir,
                    ),
                )
            except ValueError:
                continue

    discovered.extend(discover_persona_template_profiles())

    return discovered


def discover_persona_template_profiles(personas_dir: Path | None = None) -> list[PersonaImportSource]:
    from archivebox.config.constants import CONSTANTS

    templates: list[PersonaImportSource] = []
    candidate_roots: list[Path] = []

    if personas_dir is not None:
        candidate_roots.append(personas_dir.expanduser())
    else:
        candidate_roots.extend(
            [
                CONSTANTS.PERSONAS_DIR.expanduser(),
            ],
        )

    seen_roots: set[Path] = set()
    for personas_root in candidate_roots:
        resolved_root = personas_root.resolve()
        if resolved_root in seen_roots:
            continue
        seen_roots.add(resolved_root)

        if not _path_is_dir(resolved_root):
            continue

        for persona_dir in sorted(
            (path for path in _iter_children(resolved_root) if _path_is_dir(path)),
            key=lambda path: path.name.lower(),
        ):
            for candidate_dir_name in PERSONA_PROFILE_DIR_CANDIDATES:
                user_data_dir = persona_dir / candidate_dir_name
                if not _path_is_dir(user_data_dir):
                    continue

                for profile_dir in _list_profile_names(user_data_dir):
                    try:
                        templates.append(
                            resolve_browser_profile_source(
                                browser="persona",
                                source_name=persona_dir.name,
                                user_data_dir=user_data_dir,
                                profile_dir=profile_dir,
                            ),
                        )
                    except ValueError:
                        continue

    return templates


def resolve_browser_import_source(browser: str, profile_dir: str | None = None) -> PersonaImportSource:
    browser = browser.lower().strip()
    if host_profiles := os.environ.get("ARCHIVEBOX_HOST_BROWSER_PROFILES"):
        label = BROWSER_LABELS.get(browser, browser)
        exported = Path(host_profiles) / f"{label} - {profile_dir or 'Default'}"
        if exported.is_dir():
            return resolve_custom_import_source(str(exported))
    if browser not in BROWSER_PROFILE_FINDERS:
        supported = ", ".join(BROWSER_PROFILE_FINDERS)
        raise ValueError(f"Unknown browser: {browser}. Supported browsers: {supported}")

    user_data_dir = BROWSER_PROFILE_FINDERS[browser]()
    if not user_data_dir:
        raise ValueError(
            f"Could not find {browser} profile directory. Use --source /path/to/browser-data. "
            "For Docker on macOS/Windows, import on the host into the shared data directory first.",
        )

    chosen_profile = profile_dir or pick_default_profile_dir(user_data_dir)
    if not chosen_profile:
        raise ValueError(f"Could not find a profile in {user_data_dir}")

    return resolve_browser_profile_source(
        browser=browser,
        user_data_dir=user_data_dir,
        profile_dir=chosen_profile,
    )


def resolve_browser_profile_source(
    browser: str,
    user_data_dir: Path,
    profile_dir: str,
    source_name: str | None = None,
    browser_binary: str | None = None,
) -> PersonaImportSource:
    resolved_root = user_data_dir.expanduser()
    if not resolved_root.is_absolute():
        resolved_root = resolved_root.resolve()
    if not resolved_root.exists():
        raise ValueError(f"Profile root does not exist: {resolved_root}")
    if Path(profile_dir).name != profile_dir or profile_dir in {".", ".."}:
        raise ValueError("Profile must be a directory name within the source browser root.")
    if not profile_dir.strip():
        raise ValueError("Profile directory name cannot be empty.")

    profile_path = resolved_root / profile_dir
    if not _looks_like_profile_dir(profile_path):
        raise ValueError(f"Profile directory does not look valid: {profile_path}")

    return PersonaImportSource(
        kind="browser-profile",
        browser=browser,
        source_name=source_name,
        user_data_dir=resolved_root,
        profile_dir=profile_dir,
        browser_binary=browser_binary,
    )


def resolve_custom_import_source(raw_value: str, profile_dir: str | None = None) -> PersonaImportSource:
    raw_value = raw_value.strip()
    if not raw_value:
        raise ValueError("Provide an absolute browser profile path or a CDP URL.")

    if _looks_like_cdp_url(raw_value):
        return PersonaImportSource(kind="cdp", cdp_url=raw_value)

    source_path = Path(raw_value).expanduser()
    if not source_path.is_absolute():
        raise ValueError("Custom browser path must be an absolute path.")
    if not source_path.exists():
        raise ValueError(f"Custom browser path does not exist: {source_path}")

    explicit_profile = profile_dir.strip() if profile_dir else ""
    for profile_root in PERSONA_PROFILE_DIR_CANDIDATES:
        root = source_path / profile_root
        if root.is_dir():
            selected = explicit_profile or pick_default_profile_dir(root)
            if selected:
                return resolve_browser_profile_source(
                    browser="persona",
                    source_name=source_path.name,
                    user_data_dir=root.resolve(),
                    profile_dir=selected,
                )
    if _looks_like_profile_dir(source_path):
        if explicit_profile and explicit_profile != source_path.name:
            raise ValueError("Profile name does not match the provided profile directory path.")
        return resolve_browser_profile_source(
            browser="custom",
            user_data_dir=source_path.parent.resolve(),
            profile_dir=source_path.name,
        )

    chosen_profile = explicit_profile or pick_default_profile_dir(source_path)
    if not chosen_profile:
        raise ValueError(
            "Could not find a Chromium profile in that directory. "
            "Provide an exact profile directory path or fill in the profile name field.",
        )

    return resolve_browser_profile_source(
        browser="custom",
        user_data_dir=source_path.resolve(),
        profile_dir=chosen_profile,
    )


def pick_default_profile_dir(user_data_dir: Path) -> str | None:
    profiles = _list_profile_names(user_data_dir)
    if not profiles:
        return None
    if "Default" in profiles:
        return "Default"
    return profiles[0]


def resolve_source_browser_binary(source: PersonaImportSource) -> str:
    """Use the originating browser so OS-protected cookies use the correct keychain."""
    if source.browser_binary:
        return str(Path(source.browser_binary).expanduser().resolve())
    names = {
        "chrome": ("Google Chrome", "google-chrome"),
        "chrome-beta": ("Google Chrome Beta", "google-chrome-beta"),
        "chromium": ("Chromium", "chromium"),
        "brave": ("Brave Browser", "brave-browser"),
        "edge": ("Microsoft Edge", "microsoft-edge"),
    }
    app, executable = names.get(source.browser, ("", ""))
    candidates = []
    if platform.system() == "Darwin" and app:
        candidates = [
            Path("/Applications") / f"{app}.app/Contents/MacOS/{app}",
            Path.home() / f"Applications/{app}.app/Contents/MacOS/{app}",
        ]
    elif platform.system() == "Windows":
        relative = {
            "chrome": "Google/Chrome/Application/chrome.exe",
            "chrome-beta": "Google/Chrome Beta/Application/chrome.exe",
            "edge": "Microsoft/Edge/Application/msedge.exe",
            "brave": "BraveSoftware/Brave-Browser/Application/brave.exe",
            "chromium": "Chromium/Application/chrome.exe",
        }.get(source.browser)
        if relative:
            candidates = [
                Path(os.environ[root]) / relative for root in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)") if os.environ.get(root)
            ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if executable and (found := shutil.which(executable)):
        return found
    raise ValueError(
        f"Source {source.browser} browser executable not found. Use --browser-binary with the originating Chromium browser. "
        "For Docker, run persona create --import on the browser's host into the shared data directory first: "
        "the container cannot decrypt cookies using the host's macOS Keychain or Windows credentials.",
    )


def import_persona_from_source(
    persona: Persona,
    source: PersonaImportSource,
    *,
    copy_profile: bool = True,
    import_cookies: bool = True,
    capture_storage: bool = False,
) -> PersonaImportResult:
    # Stage all work before replacing an existing, working identity.
    persona.ensure_dirs()
    result = PersonaImportResult(source=source)
    auth_payload = None
    expected_cookies = 0
    browser_binary = None
    native_cookie_browsers = {"chrome", "chromium", "brave", "edge", "vivaldi", "opera", "opera_gx"}
    # browser-cookie3 needs a desktop D-Bus session on Linux. In a headless
    # environment, let the originating browser decode its own profile instead.
    has_native_cookie_decoder = platform.system() != "Linux" or bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
    native_cookie_import = source.kind == "browser-profile" and source.browser in native_cookie_browsers and has_native_cookie_decoder
    persona_profile = source.kind == "browser-profile" and source.browser == "persona"
    export_dir = None
    if persona_profile and (import_cookies or capture_storage):
        from archivebox.config.constants import CONSTANTS

        assert source.user_data_dir is not None
        source_dir = source.user_data_dir.parent
        # A managed browser can have logins before its first export. Only
        # open a staged copy from this collection. Profiles moved from another
        # host need both portable files, and a partial export must never be
        # replaced with whatever cookies happen to be in the profile.
        exports = [source_dir / name for name in ("auth.json", "cookies.txt")]
        if all(path.is_file() for path in exports):
            export_dir = source_dir
        elif source_dir.parent != CONSTANTS.PERSONAS_DIR.resolve() or any(path.exists() for path in exports):
            raise ValueError("This persona has no complete portable cookie export. Re-import it on the original browser host first.")
    if source.kind == "browser-profile" and export_dir is None and (import_cookies or capture_storage):
        if not native_cookie_import and not persona_profile:
            browser_binary = resolve_source_browser_binary(source)
        assert source.profile_path is not None
        for cookie_db in (source.profile_path / "Network" / "Cookies", source.profile_path / "Cookies"):
            if cookie_db.is_file():
                with sqlite3.connect(f"{cookie_db.as_uri()}?mode=ro", uri=True) as conn:
                    expected_cookies = conn.execute(
                        "SELECT COUNT(*) FROM cookies WHERE expires_utc = 0 OR expires_utc > ?",
                        (int((time.time() + 11644473600) * 1_000_000),),
                    ).fetchone()[0]
                break
    with tempfile.TemporaryDirectory(prefix=f".{persona.pk.hex}-import-", dir=persona.path.parent) as tmp:
        stage = Path(tmp)
        staged_profile = stage / "chrome_profile"
        if source.kind == "browser-profile":
            assert source.user_data_dir and source.profile_path
            if copy_profile or import_cookies or capture_storage:
                run_browser_profile(
                    action="import",
                    source_dir=str(source.user_data_dir),
                    destination_dir=str(staged_profile),
                    profile_dir=source.profile_dir,
                )
                result.profile_copied = copy_profile
        elif copy_profile:
            result.warnings.append(
                "CDP imports capture cookies and open-tab storage, not browser settings. Use --source for a full profile import.",
            )

        if import_cookies or capture_storage:
            if export_dir is not None:
                auth_payload = json.loads((export_dir / "auth.json").read_text())
                if not isinstance(auth_payload, dict) or not isinstance(auth_payload.get("cookies"), list):
                    raise ValueError("Invalid persona auth.json: expected a cookies list.")
                for name in ("auth.json", "cookies.txt"):
                    shutil.copy2(export_dir / name, stage / name)
                success, message = True, ""
            elif native_cookie_import:
                auth_payload = export_profile_cookies(source, staged_profile, stage)
                success, message = True, ""
            else:
                # Custom browsers and headless Linux use the originating browser.
                # Desktop imports use their OS decoder without launching or probing.
                launch_profile = stage / "export_profile"
                if source.kind == "browser-profile":
                    run_browser_profile(action="copy", source_dir=str(staged_profile), destination_dir=str(launch_profile))
                success, auth_payload, message = export_browser_state(
                    user_data_dir=launch_profile if source.kind == "browser-profile" else None,
                    cdp_url=source.cdp_url,
                    profile_dir="Default" if source.kind == "browser-profile" else None,
                    chrome_binary=browser_binary,
                    cookies_output_file=stage / "cookies.txt" if import_cookies else None,
                    auth_output_file=stage / "auth.json",
                )
            if not success:
                raise ValueError(message or "Browser state export failed; persona was not replaced.")
            if expected_cookies and not (auth_payload or {}).get("cookies"):
                raise ValueError(
                    "The source has cookies but the browser exported none. Run the import on the source host "
                    "with the original browser and unlock its OS keychain; the existing persona was not replaced.",
                )
            if import_cookies:
                result.cookies_imported = True
                result.cookie_count = len((auth_payload or {}).get("cookies", []))
            if capture_storage:
                result.storage_captured = True

        from django.db import transaction
        from archivebox.storage.inputs import publish_persona, refresh_persona
        from archivebox.storage.personas import publish_profile

        with persona.lock_runtime_for_crawl():
            refresh_persona(persona, profile=result.profile_copied)
            if import_cookies or capture_storage:
                result.user_agent_imported = _apply_imported_user_agent(persona, auth_payload)
            if result.profile_copied:
                target = Path(persona.CHROME_USER_DATA_DIR)
                if target.exists():
                    shutil.rmtree(target)
                staged_profile.rename(target)

            # Keep full CDP cookie attributes in addition to cookies.txt.
            written = []
            for filename in ("cookies.txt", "auth.json"):
                exported = stage / filename
                if exported.exists():
                    exported.chmod(0o600)
                    exported.replace(persona.path / filename)
                    written.append(filename)

            # Django admin wraps creation in a transaction. Never transfer a
            # profile until that transaction commits and releases its locks.
            publish = publish_profile if result.profile_copied else publish_persona
            transaction.on_commit(lambda: publish(persona, written))
    return result


def export_profile_cookies(source: PersonaImportSource, staged_profile: Path, output: Path) -> dict:
    """Decode with the host keychain, never by starting the user's browser."""
    import browser_cookie3

    payload = {"TYPE": "auth", "cookies": [], "localStorage": {}, "sessionStorage": {}}
    jar = MozillaCookieJar(str(output / "cookies.txt"))
    assert source.profile_path
    for relative in (Path("Network/Cookies"), Path("Cookies")):
        original = source.profile_path / relative
        if not original.is_file():
            continue
        database = staged_profile / "Default" / relative
        for suffix in ("", "-wal", "-shm"):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
        # SQLite backup includes committed WAL data even while the browser is open.
        with sqlite3.connect(f"{original.as_uri()}?mode=ro", uri=True) as reader:
            with sqlite3.connect(database) as writer:
                reader.backup(writer)
        try:
            cookies = getattr(browser_cookie3, source.browser)(
                cookie_file=str(database),
                key_file=str(staged_profile / "Local State"),
            )
        except Exception as err:
            raise ValueError(
                "Could not decrypt browser cookies. Run the import as your desktop user on the browser host "
                "with its OS keychain unlocked. Mounting macOS/Windows browser files into Linux does not provide "
                "the decryption keys. The existing persona was not replaced.",
            ) from err
        with sqlite3.connect(database) as connection:
            connection.row_factory = sqlite3.Row
            columns = {row[1] for row in connection.execute("PRAGMA table_info(cookies)")}
            metadata_columns = [
                name
                for name in ("host_key", "path", "name", "samesite", "top_frame_site_key", "has_cross_site_ancestor")
                if name in columns
            ]
            rows = {
                (row["host_key"], row["path"], row["name"]): dict(row)
                for row in connection.execute("SELECT " + ", ".join(metadata_columns) + " FROM cookies")
            }
        for cookie in cookies:
            if cookie.is_expired():
                continue
            jar.set_cookie(cookie)
            item = {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path,
                "secure": bool(cookie.secure),
                "httpOnly": cookie.has_nonstandard_attr("HTTPOnly"),
            }
            if cookie.expires:
                item["expires"] = cookie.expires
            row = rows.get((cookie.domain, cookie.path, cookie.name), {})
            site = row.get("samesite")
            same_site = {0: "None", 1: "Lax", 2: "Strict"}.get(site) if site is not None else None
            if same_site:
                item["sameSite"] = same_site
            if row.get("top_frame_site_key"):
                item["partitionKey"] = {
                    "topLevelSite": row["top_frame_site_key"],
                    "hasCrossSiteAncestor": bool(row.get("has_cross_site_ancestor", False)),
                }
            payload["cookies"].append(item)
        break
    jar.save(ignore_discard=True, ignore_expires=False)
    (output / "auth.json").write_text(json.dumps(payload) + "\n")
    return payload


def run_browser_profile(**request) -> dict:
    from abx_dl.execution import iter_plugin_command
    from archivebox.config.constants import CONSTANTS
    from archivebox.plugins.discovery import get_plugin_catalog

    command = get_plugin_catalog().find_command("browser-profile")
    result = {}
    try:
        # A profile may contain large offline stores; cancellation still reaps the command.
        for line in iter_plugin_command(command, stdin=[json.dumps(request)], cwd=CONSTANTS.DATA_DIR, timeout=None):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict):
                result = payload
    except subprocess.CalledProcessError as error:
        raise ValueError(error.stderr.strip() or "Browser profile preparation failed") from error
    return result


def export_browser_state(
    *,
    user_data_dir: Path | None = None,
    cdp_url: str | None = None,
    profile_dir: str | None = None,
    chrome_binary: str | None = None,
    cookies_output_file: Path | None = None,
    auth_output_file: Path | None = None,
) -> tuple[bool, dict | None, str]:
    if not user_data_dir and not cdp_url:
        return False, None, "Missing browser source."

    from archivebox.config.common import get_config
    from archivebox.plugins.discovery import get_plugin_catalog

    try:
        command = get_plugin_catalog().find_command("browser-export-state")
    except ValueError as error:
        return False, None, str(error)
    request = {
        "config": get_config().model_dump(mode="json"),
        "user_data_dir": str(user_data_dir) if user_data_dir else "",
        "cdp_url": cdp_url or "",
        "profile_dir": profile_dir or "",
        "browser_binary": chrome_binary or "",
    }
    temp_dir: Path | None = None
    tmp_cookies_file: Path | None = None
    tmp_auth_file: Path | None = None

    if cookies_output_file and cookies_output_file.exists():
        temp_dir = Path(tempfile.mkdtemp(prefix="ab_browser_state_"))
        tmp_cookies_file = temp_dir / "cookies.txt"
        request["cookies_output_file"] = str(tmp_cookies_file)
    elif cookies_output_file:
        request["cookies_output_file"] = str(cookies_output_file)

    if auth_output_file and auth_output_file.exists():
        temp_dir = temp_dir or Path(tempfile.mkdtemp(prefix="ab_browser_state_"))
        tmp_auth_file = temp_dir / "auth.json"
        request["auth_output_file"] = str(tmp_auth_file)
    elif auth_output_file:
        request["auth_output_file"] = str(auth_output_file)
    else:
        temp_dir = temp_dir or Path(tempfile.mkdtemp(prefix="ab_browser_state_"))
        tmp_auth_file = temp_dir / "auth.json"
        request["auth_output_file"] = str(tmp_auth_file)

    try:
        result = subprocess.run(
            [str(command.path), *command.args],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return False, None, "Browser state export timed out."
    except FileNotFoundError:
        return False, None, "The browser state command was not found."
    except Exception as err:
        return False, None, f"Browser state export failed: {err}"

    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip() or "Browser state export failed."
        return False, None, message

    auth_payload: dict | None = None
    if cookies_output_file and tmp_cookies_file and tmp_cookies_file.exists():
        _merge_netscape_cookies(cookies_output_file, tmp_cookies_file)
    if auth_output_file and tmp_auth_file and tmp_auth_file.exists():
        _merge_auth_storage(auth_output_file, tmp_auth_file)
        auth_payload = _load_auth_storage(tmp_auth_file)
    elif auth_output_file and auth_output_file.exists():
        auth_payload = _load_auth_storage(auth_output_file)
    elif tmp_auth_file and tmp_auth_file.exists():
        auth_payload = _load_auth_storage(tmp_auth_file)

    if temp_dir and temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)

    return True, auth_payload, (result.stderr or result.stdout or "").strip()


def _list_profile_names(user_data_dir: Path) -> list[str]:
    if not _path_is_dir(user_data_dir):
        return []

    profiles: list[str] = []
    for child in sorted(_iter_children(user_data_dir), key=lambda path: path.name.lower()):
        if not _path_is_dir(child):
            continue
        if child.name == "System Profile":
            continue
        if child.name == "Default" or child.name.startswith("Profile ") or child.name.startswith("Guest Profile"):
            if _looks_like_profile_dir(child):
                profiles.append(child.name)
                continue
        if _looks_like_profile_dir(child):
            profiles.append(child.name)
    return profiles


def _looks_like_profile_dir(path: Path) -> bool:
    if not _path_is_dir(path):
        return False

    marker_paths = (
        path / "Preferences",
        path / "History",
        path / "Cookies",
        path / "Network" / "Cookies",
        path / "Local Storage",
        path / "Session Storage",
    )

    if any(_path_exists(marker) for marker in marker_paths):
        return True

    return any(path.name == prefix or path.name.startswith(prefix) for prefix in BROWSER_PROFILE_DIR_NAMES)


def _looks_like_cdp_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"ws", "wss", "http", "https"} and bool(parsed.netloc)


def _parse_netscape_cookies(path: Path) -> dict[tuple[str, str, str], tuple[str, str, str, str, str, str, str]]:
    cookies: dict[tuple[str, str, str], tuple[str, str, str, str, str, str, str]] = {}
    if not path.exists():
        return cookies

    for line in path.read_text().splitlines():
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, include_subdomains, cookie_path, secure, expiry, name, value = parts[:7]
        cookies[(domain.removeprefix("#HttpOnly_"), cookie_path, name)] = (
            domain,
            include_subdomains,
            cookie_path,
            secure,
            expiry,
            name,
            value,
        )
    return cookies


def _write_netscape_cookies(
    path: Path,
    cookies: dict[tuple[str, str, str], tuple[str, str, str, str, str, str, str]],
) -> None:
    lines = list(NETSCAPE_COOKIE_HEADER)
    for cookie in cookies.values():
        lines.append("\t".join(cookie))
    path.write_text("\n".join(lines) + "\n")


def _merge_netscape_cookies(existing_file: Path, new_file: Path) -> None:
    existing = _parse_netscape_cookies(existing_file)
    new = _parse_netscape_cookies(new_file)
    existing.update(new)
    _write_netscape_cookies(existing_file, existing)


def _merge_auth_storage(existing_file: Path, new_file: Path) -> None:
    existing_payload = _load_auth_storage(existing_file)
    new_payload = _load_auth_storage(new_file)

    existing_local = existing_payload.setdefault("localStorage", {})
    existing_session = existing_payload.setdefault("sessionStorage", {})

    for origin, payload in (new_payload.get("localStorage") or {}).items():
        existing_local[origin] = {**existing_local.get(origin, {}), **payload}
    for origin, payload in (new_payload.get("sessionStorage") or {}).items():
        existing_session[origin] = {**existing_session.get(origin, {}), **payload}

    origins = existing_payload.get("origins", [])
    known_origins = {entry["origin"] for entry in [*origins, *new_payload.get("origins", [])]}
    for kind in ("localStorage", "sessionStorage"):
        for origin, values in (new_payload.get(kind) or {}).items():
            if origin in known_origins:
                origins = _merge_origin_entries(
                    origins,
                    [{"origin": origin, kind: [{"name": name, "value": value} for name, value in values.items()]}],
                    "origin",
                )
    origins = _merge_origin_entries(origins, new_payload.get("origins", []), "origin")
    tabs = _merge_origin_entries(existing_payload.get("tabs", []), new_payload.get("tabs", []), "url")

    cookies = _merge_cookie_dicts(existing_payload.get("cookies") or [], new_payload.get("cookies") or [])

    merged = {
        **existing_payload,
        **new_payload,
        "cookies": cookies,
        "localStorage": existing_local,
        "sessionStorage": existing_session,
        "origins": origins,
        "tabs": tabs,
        "user_agent": new_payload.get("user_agent") or existing_payload.get("user_agent") or "",
    }
    existing_file.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n")


def _merge_named_entries(existing, incoming, key):
    merged = {json.dumps(entry[key], sort_keys=True): entry for entry in existing}
    for entry in incoming:
        identity = json.dumps(entry[key], sort_keys=True)
        merged[identity] = {**merged.get(identity, {}), **entry}
    return list(merged.values())


def _merge_origin_entries(existing, incoming, identity_key):
    merged = {entry[identity_key]: entry for entry in existing}
    for entry in incoming:
        previous = merged.get(entry[identity_key], {})
        result = {**previous, **entry}
        for kind in ("localStorage", "sessionStorage"):
            if kind in entry:
                result[kind] = _merge_named_entries(previous.get(kind, []), entry[kind], "name")
        if "indexedDB" in entry:

            def database_identity(database):
                return (database.get("name") or database.get("data", {}).get("databaseName"), "dexie" if "data" in database else "native")

            databases = {database_identity(database): database for database in previous.get("indexedDB", [])}
            for database in entry["indexedDB"]:
                identity = database_identity(database)
                old_database = databases.pop(identity, {})
                combined = {**old_database, **database}
                if "stores" in database and "data" not in database:
                    stores = {store["name"]: store for store in old_database.get("stores", [])}
                    for store in database["stores"]:
                        old_store = stores.get(store["name"], {})
                        records = {}
                        for record in [*old_store.get("records", []), *store.get("records", [])]:
                            key = record.get("key", record.get("keyEncoded"))
                            key_path = store.get(
                                "keyPathArray",
                                store.get("keyPath", old_store.get("keyPathArray", old_store.get("keyPath"))),
                            )
                            if key is None and key_path:

                                def value_at(path):
                                    value = record.get("value", {})
                                    for component in path.split("."):
                                        value = value.get(component) if isinstance(value, dict) else None
                                    return value

                                key = [value_at(path) for path in key_path] if isinstance(key_path, list) else value_at(key_path)
                                if isinstance(key, list) and any(component is None for component in key):
                                    key = None
                            # Encoded values without explicit keys cannot safely be decoded here.
                            # Keep distinct unknown identities instead of collapsing them into null.
                            record_identity = (
                                ("key", json.dumps(key, sort_keys=True))
                                if key is not None
                                else ("record", json.dumps(record, sort_keys=True))
                            )
                            records[record_identity] = record
                        stores[store["name"]] = {**old_store, **store, "records": list(records.values())}
                    combined["stores"] = list(stores.values())
                elif isinstance(database.get("data"), str) and isinstance(old_database.get("data"), str):
                    old_export = json.loads(old_database["data"])
                    new_export = json.loads(database["data"])
                    old_data, new_data = old_export["data"], new_export["data"]
                    combined_data = {**old_data, **new_data}
                    for key, field_identity in (("tables", "name"), ("data", "tableName")):
                        if key in new_data:
                            combined_data[key] = _merge_named_entries(old_data.get(key, []), new_data[key], field_identity)
                    previous_tables = {table["tableName"]: table for table in old_data.get("data", [])}
                    incoming_tables = {table["tableName"]: table for table in new_data.get("data", [])}
                    for table in combined_data.get("data", []):
                        name = table["tableName"]
                        if name in incoming_tables:
                            # Dexie owns primary-key interpretation; apply older rows first
                            # and incoming rows last so omitted records remain available.
                            table["rows"] = [*previous_tables.get(name, {}).get("rows", []), *incoming_tables[name].get("rows", [])]
                    combined["data"] = json.dumps({**old_export, **new_export, "data": combined_data})
                    combined["stores"] = _merge_named_entries(old_database.get("stores", []), database.get("stores", []), "name")
                databases[identity] = combined
            result["indexedDB"] = list(databases.values())
        merged[entry[identity_key]] = result
    return list(merged.values())


def _load_auth_storage(path: Path) -> dict:
    if not path.exists():
        return {
            "TYPE": "auth",
            "cookies": [],
            "localStorage": {},
            "sessionStorage": {},
        }
    try:
        payload = json.loads(path.read_text())
    except json.JSONDecodeError:
        return {
            "TYPE": "auth",
            "cookies": [],
            "localStorage": {},
            "sessionStorage": {},
        }
    if not isinstance(payload, dict):
        return {
            "TYPE": "auth",
            "cookies": [],
            "localStorage": {},
            "sessionStorage": {},
        }
    return payload


def _merge_cookie_dicts(existing: list[dict], new: list[dict]) -> list[dict]:
    merged: dict[tuple[str, str, str], dict] = {}
    for cookie in existing:
        key = (str(cookie.get("domain") or ""), str(cookie.get("path") or "/"), str(cookie.get("name") or ""))
        merged[key] = cookie
    for cookie in new:
        key = (str(cookie.get("domain") or ""), str(cookie.get("path") or "/"), str(cookie.get("name") or ""))
        merged[key] = {**merged.get(key, {}), **cookie}
    return list(merged.values())


def _apply_imported_user_agent(persona: Persona, auth_payload: dict | None) -> bool:
    if not auth_payload:
        return False

    user_agent = str(auth_payload.get("user_agent") or "").strip().replace("HeadlessChrome/", "Chrome/")
    if not user_agent:
        return False

    config = dict(persona.config or {})
    if config.get("USER_AGENT") == user_agent:
        return False

    config["USER_AGENT"] = user_agent
    persona.config = config
    persona.save(update_fields=["config"])
    return True
