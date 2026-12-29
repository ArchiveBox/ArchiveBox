"""Build the collection's config model when a caller first needs plugin fields."""

from __future__ import annotations

import json
import re
import secrets
import shutil
import sys
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Literal, cast
from urllib.parse import urlparse

from abx_plugins.plugins.base.utils import build_config_model
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter, create_model, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from archivebox.plugins.discovery import get_plugin_config_resolver, get_search_backends
from archivebox.plugins.selection import parse_plugin_selection

from .allauth import AllauthConfig
from .common import (
    _SCOPE_CRAWL_EXECUTION,
    _SCOPE_CRAWL_FROZEN,
    _SCOPE_SERVER,
    PluginSchemaDocuments,
    _environment_config,
    _explicit_plugin_enabled_keys,
    _is_cookie_file_config_key,
    _plugin_config_properties,
    _plugin_enabled_config_keys,
    _resolve_cookie_file_paths,
    filter_crawl_env,
    host_config_keys,
    normalize_runtime_config,
    parse_delete_after,
    rprint,
)
from .configset import COMPUTED_CONFIG_KEYS, BaseConfigSet
from .constants import CONSTANTS
from .ldap import LDAPConfig
from .permissions import IN_DOCKER
from .version import get_BUILD_TIME, get_COMMIT_HASH

# The same boolean decoder handles every explicitly supplied plugin enable flag.
_BOOL_ADAPTER = TypeAdapter(bool, config=ConfigDict(defer_build=True))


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

    UI_THEME: Literal["light", "dark"] = Field(
        default="light",
        description="Default color theme for the web interface.",
    )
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
    ANONYMOUS_PERSONA: str = Field(
        default="Anonymous",
        description="Public Persona for anonymous captures.",
    )
    PUBLIC_ADD_VIEW: bool = Field(
        default=False,
        description="Offer sign-in to save missing URLs.",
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
    # A process can select a collection after importing this schema.
    DATABASE_NAME: str = Field(default_factory=lambda: str(CONSTANTS.DATABASE_FILE), alias="ARCHIVEBOX_DATABASE_NAME")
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


class ArchivingConfig(BaseConfigSet):
    toml_section_header: str = "ARCHIVING_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_CRAWL_FROZEN)

    PLUGINS: str = Field(
        default="",
        description=("Internal capture plugin selector. Blank inherits the enabled plugins."),
    )
    PARSER: str = Field(default="auto", description="Parser used to read the submitted Crawl input document.")
    CRAWL_ALGORITHM: Literal["auto", "urls-one-by-one", "urls-all-at-once"] = "urls-all-at-once"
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

    TIMEOUT: int = Field(default=10 * 60)
    CRAWL_MAX_URLS: int = Field(
        default=1_000,
        description="Limit the number of URLs each crawl attempts to archive, including submitted URLs and links discovered while crawling.",
    )
    CRAWL_MAX_SIZE: int = Field(default=10_000_000_000, description="Maximum total capture size in bytes (0 = unlimited).")
    CRAWL_TIMEOUT: int = Field(default=30 * 24 * 60 * 60, description="Maximum total crawl runtime in seconds (0 = unlimited).")
    CRAWL_AFFINITY: str = Field(
        default="",
        description="Limit crawl claims to machines matching a Django field search.",
    )
    CRAWL_MAX_CONCURRENT_SNAPSHOTS: int = Field(
        default=2,
        ge=0,
        description="Automatic concurrency based on available resources (0), or an explicit per-crawl ceiling.",
    )
    SNAPSHOT_MAX_SIZE: int = Field(default=750 * 1024 * 1024, description="Maximum size per snapshot in bytes (0 = unlimited).")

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

    # Match action endpoints on their own hosts. Words such as "vote", "share"
    # and "post" also occur in article paths and nested URLs on unrelated sites.
    DEFAULT_URL_DENYLIST: str = Field(
        default=(
            r"^https?://(?:"
            r"(?:[\w-]+\.)*(?:gstatic\.com|googleapis\.com/css)|fonts\.googleapis\.com/(?:css2|icon)|"
            r"news\.ycombinator\.com/(?:vote|hide|unhide|reply|fave|flag|submitlink|login|logout)"  # codespell:ignore fave
            r"|(?:(?:www|old|new)\.)?reddit\.com/(?:(?:r/[^/?#]+/)?submit|message/compose|api/(?:vote|save|unsave|hide|unhide|report))"
            # Only the analytics button is disposable. Quotes, replies and
            # edit histories can lead to other posts or different content.
            r"|(?:(?:www|mobile)\.)?(?:twitter|x)\.com/(?:intent/(?:like|favorite|retweet|follow|tweet|post)|compose/(?:tweet|post)"
            r"|share|messages/compose|i/jf/onboarding/web|i/flow/(?:login|signup)|(?:[A-Za-z0-9_]+|i/web)/status/[0-9]+/analytics)"
            r"|platform\.twitter\.com/widgets/(?:tweet_button|widget_iframe)\.[\w.-]+\.html"
            r"|bsky\.app/intent/compose|(?:www\.)?threads\.(?:net|com)/intent/post"
            r"|(?:(?:www|m|[a-z]{2}-[a-z]{2})\.)?facebook\.com/(?:share\.php|(?:sharer/)?sharer\.php|dialog/share|"
            r"(?:v[0-9]+\.[0-9]+/)?plugins/(?:like|share_button)\.php)"
            r"|(?:www\.)?linkedin\.com/(?:shareArticle|sharing/share-offsite|cws/share|messaging/compose|signup/cold-join)"
            r"|accounts\.google\.com/(?:ServiceLogin|AccountChooser|Logout|gsi/button)"
            r"|widgets\.wp\.com/likes(?:/master\.html)?"
            r"|(?:stackoverflow\.com|[\w.-]+\.stackexchange\.com|serverfault\.com|superuser\.com|askubuntu\.com|mathoverflow\.net)/posts/[0-9]+/edit"
            r"|(?:www\.)?pinterest\.com/pin/create/(?:button|link)"
            r"|(?:t\.me|telegram\.me)/share/url|(?:api|web)\.whatsapp\.com/send"
            r"|(?:www\.|draft\.)?blogger\.com/(?:comment/delete|share-post)/[0-9]+/[0-9]+"
            r"|github\.com/(?:login|signup|contact/report-(?:content|abuse))"
            # arXiv includes a hidden placeholder link on paper pages.
            r"|arxiv\.org/IgnoreMe"
            r"|(?:www\.)?instagram\.com/accounts/login|medium\.com/m/signin|stackoverflow\.com/users/(?:login|signup)"
            r"|(?:www\.)?amazon\.com/ap/(?:signin|register)|data\.amazon\.com/api/marketplaces/[^/?#]+/cart/carts/retail/items"
            r"|www\.googletagmanager\.com/(?:gtag/js|ns\.html)|[^/?#]+/(?:[^/?#]+/)?wp-login\.php"
            # These are player probes and telemetry. Leave media streams,
            # captions, and redirect links to actual destinations eligible.
            r"|[\w.-]+\.googlevideo\.com/(?:initplayback|generate_204)"
            r"|(?:(?:www|m|s)\.)?youtube\.com/(?:ytcs/(?:adinteraction|adview)|pcs/activeview|generate_204|"
            r"api/stats/(?:ads|atr|delayplay|playback|qoe|watchtime))"
            r"|sponsored-ads\.amazon\.com/(?:imp|px)|ad\.doubleclick\.net/ddm/(?:activity|trackimp)/[^?#]*"  # codespell:ignore doubleclick
            r"|ade\.googlesyndication\.com/ddm/activity(?:_ext)?/[^?#]*|pagead2\.googlesyndication\.com/activeview_ext"
            r"|newassets\.hcaptcha\.com/captcha/[^?#]+/static/hcaptcha\.html"
            r"|[^/?#]+/cdn-cgi/l/email-protection|[^/?#]+/(?:[^/?#]+/)?wp-comments-post\.php"
            # Extensionless assets are easy to confuse with pages. Match the
            # resource endpoint and its parameters, not whole CDN domains.
            r"|(?:www\.)?redditstatic\.com/js/concat|qsbr\.cf2\.quoracdn\.net/[^?#]+\.webpack"
            r"|combo\.staticflickr\.com/zz/combo(?=\?[^#]*\.(?:js|css)(?:&|$))"
            r"|(?:[\w-]+\.)*(?:wikipedia|wiktionary|wikimedia)\.org/w/load\.php(?=\?(?:[^#]*&)?modules=)"
            r"|wikimedia\.org/api/rest_v1/media/math/render/(?:svg|png)/[0-9a-f]+"
            r"|[^?#]+/_next/image(?=\?(?:[^#]*&)?url=)(?=\?(?:[^#]*&)?w=[0-9]+)"
            r"|[^/?#]+/cdn-cgi/(?:image|imagedelivery)/[^?#]+"
            r"|[^/?#]+/dims[0-9]+/default/[^?#]*/(?:crop|resize)/[^?#]+(?=\?(?:[^#]*&)?url=)"
            r"|opengraph\.githubassets\.com/[0-9a-f]+/[^?#]+|camo\.githubusercontent\.com/[0-9a-f]{40,64}/[0-9a-f]+"
            r"|(?:[^?#]+/wp-json/oembed/1\.0/embed|publish\.(?:x|twitter)\.com/oembed|(?:www\.)?youtube\.com/oembed)(?=\?(?:[^#]*&)?url=)"
            r")/?(?:[?#]|$)"
            # Older manifests include XML namespaces followed by encoded
            # quotes from inline SVG. Keep links to specifications eligible.
            r"|^https?://(?:www\.)?(?:w3\.org/(?:1999/(?:xhtml|xlink|02/22-rdf-syntax-ns)|2000/(?:svg|01/rdf-schema)"
            r"|1998/Math/MathML|XML/1998/namespace|2001/XMLSchema(?:-instance)?|2005/Atom|TR/[^?#]+\.dtd)"
            r"|ogp\.me/ns(?:/[\w-]+)?|purl\.org/(?:dc|DC)/(?:elements/1\.[01]|terms)|xmlns\.com/foaf/0\.1"
            r"|sitemaps\.org/schemas/sitemap/0\.9)/?(?:[?#]|%2[27]|$)"
            r"|^https?://(?:[\w-]+\.)*(?:wikipedia|wiktionary|wikimedia)\.org/(?:w/index\.php|wiki/[^?#]+)\?(?:[^#]*&)?action=edit\b"
            r"|^https?://[^?#]+\?(?:[^#]*&)?(?:replytocom|add-to-cart)=[0-9]+(?:[&#]|$)"
            # WordPress puts these buttons on the article's own path. Match
            # only their complete query, leaving share IDs and comments alone.
            r"|^https?://[^?#]+/\?(?:like_comment=[0-9]+&_wpnonce=\w+|"
            r"share=(?:twitter|facebook|reddit|telegram|jetpack-whatsapp|linkedin|pinterest|mastodon|bluesky|pocket|tumblr|email|print|x)(?:&nb=1)?)$"
            r"|^https?://(?:avatars\.githubusercontent\.com/(?:u|in)/|(?:[\w-]+\.)?gravatar\.com/avatar/|yt3\.ggpht\.com/|"
            r"pbs\.twimg\.com/(?:profile_images|card_img|media)/|www\.googleadservices\.com/pagead/).+"
        ),
        description="Base URL exclusions inherited from the machine or persona. URL_DENYLIST adds crawl-specific exclusions.",
        json_schema_extra={"x-append": True},
    )
    URL_DENYLIST: str = Field(default="", alias="URL_BLACKLIST", json_schema_extra={"x-append": True})
    # Keep assets available as explicit seeds. Separate lines let a persona
    # include one kind of file without losing the other discovery exclusions.
    DISCOVERED_URL_DENYLIST: str = Field(
        default="\n".join(
            rf"(?i)^https?://[^/?#]+/[^?#]*\.(?:{extensions})(?:[?#]|$)"
            for extensions in (
                "css",
                "[cm]?js|map|wasm|webmanifest",
                "woff2?|ttf|otf|eot",
                "avif|apng|bmp|gif|heic|heif|ico|jpe?g|jxl|png|svgz?|tiff?|webp",
            )
        ),
        description="Skip matching links when following links from a page. Directly submitted URLs can still be saved.",
        json_schema_extra={"x-append": True},
    )
    URL_ALLOWLIST: str | None = Field(default=None, alias="URL_WHITELIST", json_schema_extra={"x-append": True})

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
        return self._compile_url_patterns(self.URL_ALLOWLIST) if self.URL_ALLOWLIST else None

    @property
    def URL_DENYLIST_PTN(self) -> re.Pattern:
        return self._compile_url_patterns(self.DEFAULT_URL_DENYLIST + "\n" + self.URL_DENYLIST)

    @staticmethod
    def _compile_url_patterns(value: str) -> re.Pattern:
        patterns = []
        for line in value.splitlines():
            pattern = line.strip()
            if not pattern:
                continue
            # Each rule is independent. A leading (?i) is illegal after an
            # alternation and must stay scoped to the line that supplied it.
            if flags := re.match(r"^\(\?([aimsux]+)\)", pattern):
                pattern = f"(?{flags[1]}:{pattern[flags.end() :]})"
            elif re.fullmatch(r"[\w.*:-]+", pattern):
                prefix = "+" if pattern.startswith("*.") else "*"
                pattern = rf"^https?://(?:[^/?#:.]+\.){prefix}{re.escape(pattern.removeprefix('*.'))}(?::\d+)?(?:[/?#]|$)"
            patterns.append(pattern)
        return re.compile("|".join(patterns) or "(?!)", CONSTANTS.ALLOWDENYLIST_REGEX_FLAGS)


class SearchBackendConfig(BaseConfigSet):
    toml_section_header: str = "SEARCH_BACKEND_CONFIG"
    _scope: str = PrivateAttr(default=_SCOPE_SERVER)

    SEARCH_BACKEND_ENGINE: str = Field(default=next(iter(get_search_backends()), ""))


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
            "EXTRA_CONTEXT",
            "PERSONAS_DIR",
            "PLUGIN_CACHE_DIR",
            "SNAP_DIR",
        }
        # Server ownership does not make a per-Snapshot value available to the base crawl.
        return frozenset(runtime_derived_keys & cls._scope_by_key().keys())

    def _scoped_config(self, *, include_execution: bool) -> dict[str, Any]:
        # Hooks retain effective host values without treating them as crawl settings.
        keys = (type(self)._crawl_runtime_keys() | host_config_keys()) if include_execution else type(self)._crawl_frozen_keys()
        payload = self.model_dump(mode="json")
        return {key: payload[key] for key in keys if payload.get(key, None) is not None}

    def for_crawl(self) -> dict[str, Any]:
        """Config scoped to crawl execution, without runtime object overlays."""
        config = self._scoped_config(include_execution=True)
        # Machine.config chooses the form default. Only the selected Persona
        # belongs in a worker's environment once a Crawl has been created.
        config.pop("DEFAULT_PERSONA", None)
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
        # get_config already resolved Persona values against the worker's
        # environment. Only per-run paths and context belong in this projection.

        if crawl is not None:
            config["CRAWL_DIR"] = str(crawl_output_dir if crawl_output_dir is not None else crawl.output_dir)

        if snapshot is not None:
            config["SNAP_DIR"] = str(snapshot_output_dir if snapshot_output_dir is not None else snapshot.output_dir)

        # Staging a Persona supplies default auth paths, but a worker may
        # explicitly point at a separate cookie jar or disable import with "".
        env = _environment_config() if runtime_overrides else {}
        if runtime_overrides:
            # PERSONAS_DIR locates templates. Chrome must use the isolated
            # copy staged for this run or it will mutate the original profile.
            settings = env.keys() - type(self).runtime_derived_config_keys()
            config.update(normalize_runtime_config(runtime_overrides, exclude_keys=host_config_keys().union(settings), json_safe=False))

        _resolve_cookie_file_paths(config)
        if persona is not None and runtime_overrides and runtime_overrides.get("COOKIES_FILE"):
            # Plugin cookie paths were resolved before the runtime persona
            # was staged. A queued crawl may have frozen an empty value or
            # the template path. Preserve separately configured cookie jars.
            template = str(persona.path / "cookies.txt")
            for key, value in config.items():
                if key not in env and key.endswith("_COOKIES_FILE") and (not value or value == template):
                    config[key] = config["COOKIES_FILE"]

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
        if isinstance(self, BaseSettings):
            self._apply_environment_flags(_environment_config())
        return self

    def _apply_environment_flags(self, env: Mapping[str, Any]) -> None:
        # Expanding PLUGINS derives defaults. It cannot re-enable a hook
        # explicitly disabled on this machine, including via a SAVE_* alias.
        for key in _explicit_plugin_enabled_keys(env):
            setattr(self, key, _BOOL_ADAPTER.validate_python(env[key]))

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
        if search_backend:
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


def _plugin_config_model(plugin_schemas: PluginSchemaDocuments) -> type[BaseModel]:
    # Core definitions win over plugin declarations of the same key. Exclude
    # those declarations before building the plugin model so inheritance can
    # reuse its remaining fields without rebuilding or overriding core fields.
    properties = {
        key: prop for key, prop in _plugin_config_properties(plugin_schemas).items() if key not in ArchiveBoxBaseConfig.model_fields
    }
    # IN_DOCKER supplies a default when the image has no explicit setting.
    # An environment variable always takes precedence over collection config.
    if IN_DOCKER and "CHROME_SANDBOX" in properties:
        properties["CHROME_SANDBOX"] = {**properties["CHROME_SANDBOX"], "default": False}
    return build_config_model("ArchiveBoxPluginConfig", properties)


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
            __module__="archivebox.config.common",
        ),
    )


def _system_plugin_names(plugin_schemas: PluginSchemaDocuments) -> frozenset[str]:
    from archivebox.plugins.discovery import get_plugin_catalog, get_search_backends, plugin_module_path

    catalog = get_plugin_catalog()
    search_backends = {plugin.name for plugin in get_search_backends().values()}
    # App-only plugins configure the running server. Chrome and other mixed
    # plugins still expose their extraction settings to each persona.
    return frozenset({"opencode"}) | frozenset(
        name
        for name, schema in plugin_schemas.items()
        if (
            not schema.get("importers")
            and not catalog[name].hooks
            and any(plugin_module_path(name, module) for module in ("app", "apps", "urls", "services"))
        )
        # Search configuration belongs to the collection. A crawl selector
        # must not silently disable its index and authorize a filesystem scan.
        or name in search_backends
        or (schema.get("properties", {}).get(f"{name.upper()}_ENABLED") or {}).get("x-scope") == _SCOPE_SERVER
    )


PLUGIN_CONFIG_SCHEMAS = get_plugin_config_resolver().schemas
SYSTEM_PLUGIN_NAMES = _system_plugin_names(PLUGIN_CONFIG_SCHEMAS)
ArchiveBoxConfig = _build_archivebox_config_model(PLUGIN_CONFIG_SCHEMAS)
