"""Fingerprint the installed UI assets during the image build."""

import json
import re
from functools import cache
from hashlib import sha256
from pathlib import Path
from urllib.parse import urljoin

from django.conf import settings
from django.contrib.staticfiles import finders
from django.http import HttpRequest


PACKAGE_DIR = Path(__file__).resolve().parents[1]
STATIC_BUILD_FILE = PACKAGE_DIR / "STATIC_CACHE_KEY.json"


def _asset_sources():
    # Only claim immutable bytes for the stock finders and the fixed catalog.
    # User templates and plugin apps can change what a relative URL resolves to.
    if (
        settings.CUSTOM_TEMPLATES_ENABLED
        or settings.USE_I18N
        or settings.LOCALE_PATHS
        or settings.FORMAT_MODULE_PATH
        or tuple(settings.STATICFILES_DIRS) != settings.BUILTIN_STATICFILES_DIRS
    ):
        return None

    configured = tuple(finders.get_finders())
    if len(configured) != 2:
        return None
    filesystem, app_directories = configured
    if type(filesystem) is not finders.FileSystemFinder or type(app_directories) is not finders.AppDirectoriesFinder:
        return None
    return {
        "static_directories": [str(Path(root).resolve()) for root in settings.STATICFILES_DIRS],
        "app_directories": [str(Path(storage.location).resolve()) for storage in app_directories.storages.values()],
        "language": settings.LANGUAGE_CODE,
    }


def read_static_asset_build(path: Path) -> str | None:
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    sources = _asset_sources()
    key = metadata.get("key")
    if sources is not None and metadata.get("sources") == sources and isinstance(key, str) and re.fullmatch(r"assets-[0-9a-f]{64}", key):
        return key
    return None


@cache
def built_static_cache_key() -> str | None:
    # The build record and finder configuration are fixed for this process.
    return read_static_asset_build(STATIC_BUILD_FILE)


@cache
def has_snapshot_list_assets() -> bool:
    # Source checkouts, custom finders and older images use the individual files.
    root = PACKAGE_DIR / "templates" / "static"
    return bool(built_static_cache_key()) and all((root / name).is_file() for name in ("snapshot-list.css", "snapshot-list.js"))


def _write_snapshot_list_assets(files: dict[str, Path], directory: Path) -> None:
    # Even immutable disk hits queue behind one another in Chromium. Keep the
    # cascade order of the stock list and grid, including the nested font imports.
    styles = (
        "admin/css/base.css",
        "django_tag_editor/tag-badges.css",
        "django_record_picker/record-picker.css",
        "admin-base.css",
        "admin/css/changelists.css",
        "django_folder_sidebar/folders.css",
        "library/folders.css",
        "admin/css/responsive.css",
        "admin.css",
        "django_search_query_input/field.css",
        "search/field.css",
        "progress-monitor.css",
    )

    def stylesheet(name: str) -> str:
        def resolve(match: re.Match[str]) -> str:
            url = match[2]
            if url.startswith(("#", "/", "data:")):
                return match[0]
            target = urljoin(name, url)
            if match[1]:
                return stylesheet(target)
            return f'url("{target}"){match[3]}'

        # All these installed sheets use url(...) for imports and resources.
        return re.sub(r"""(@import\s+)?url\(['"]?([^'")]+)['"]?\)(;?)""", resolve, files[name].read_text(encoding="utf-8"))

    scripts = (
        "search/field.js",
        "django_search_query_input/field.js",
        "django_folder_sidebar/folders.js",
        "django_tag_editor/tag-layout.js",
        "library/layout.js",
    )
    for name, content in (
        ("snapshot-list.css", "\n".join(map(stylesheet, styles))),
        ("snapshot-list.js", "\n;\n".join(files[script].read_text(encoding="utf-8") for script in scripts)),
    ):
        files[name] = directory / name
        files[name].write_text(content, encoding="utf-8")


def write_static_asset_build(path: Path) -> None:
    from archivebox.core.staticfiles import admin_js_catalog

    sources = _asset_sources()
    if sources is None:
        raise RuntimeError("Cannot fingerprint static assets with nonstandard sources")

    files = {}
    for finder in finders.get_finders():
        for name, storage in finder.list([]):
            # Match Django's lookup order when two applications ship the same path.
            files.setdefault(name, Path(storage.path(name)))

    _write_snapshot_list_assets(files, path.parent)
    request = HttpRequest()
    request.method = "GET"
    catalog = admin_js_catalog(request, "").content
    digest = sha256()
    # Paths are relative to the versioned URL so a byte change in an imported
    # stylesheet, module, sprite or font invalidates the enclosing namespace.
    for name, source in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + sha256(source.read_bytes()).digest())
    digest.update(b"admin/jsi18n.js\0" + sha256(catalog).digest())
    path.write_text(json.dumps({"key": f"assets-{digest.hexdigest()}", "sources": sources}) + "\n", encoding="utf-8")


if __name__ == "__main__":
    import sys

    import django

    django.setup()
    write_static_asset_build(Path(sys.argv[1]))
