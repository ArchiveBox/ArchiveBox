from pathlib import Path

from django.conf import settings

from archivebox.config import VERSION
from archivebox.config.version import IN_DOCKER, get_COMMIT_HASH
from archivebox.core.static_asset_build import built_static_cache_key


ADMIN_STYLESHEET = Path(__file__).resolve().parent.parent / "templates" / "static" / "admin.css"


def get_static_cache_key() -> str:
    """Version the static asset tree for this build."""
    commit = get_COMMIT_HASH()
    if IN_DOCKER and not settings.DEBUG:
        # Older images and runtime overrides keep their release-scoped URLs.
        if key := built_static_cache_key() or commit:
            return key
    base_key = (commit or VERSION or "dev").strip()
    try:
        return f"{base_key}-{ADMIN_STYLESHEET.stat().st_mtime_ns}"
    except OSError:
        return base_key


def archivebox_globals(request):
    from archivebox.config.common import get_request_config
    from archivebox.core.middleware import shared_cookie_domain
    from archivebox.core.setup_wizard import is_setup_editor

    user = getattr(request, "user", None)
    machine = None
    setup_editor = False
    if getattr(user, "is_superuser", False):
        setup_editor = is_setup_editor(request, get_request_config(request))
        machine = request._archivebox_config_machine
    return {
        "VERSION": VERSION,
        "theme_cookie_domain": shared_cookie_domain(get_request_config(request)) if getattr(user, "is_authenticated", False) else None,
        "STATIC_CACHE_KEY": get_static_cache_key(),
        "current_machine": machine,
        "setup_editor": setup_editor,
    }
