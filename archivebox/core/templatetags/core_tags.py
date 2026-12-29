import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlsplit, urlunsplit

import regex
from django import template
from django.utils import timezone
from django.utils.html import escape, format_html
from django.utils.safestring import mark_safe
from django.utils.text import Truncator

from archivebox.config import CONSTANTS
from archivebox.core.permissions import can_manage_sharing, render_permission_icon
from archivebox.core.tag_colors import tag_color_style
from archivebox.misc.logging_util import printable_filesize
from archivebox.misc.serve_static import CODE_PREVIEW_EXTS
from archivebox.core.routes_util import (
    build_snapshot_detail_url,
    build_snapshot_files_url,
    build_snapshot_role_output_url,
    build_snapshot_url,
    build_snapshot_zip_url,
    domain_favicon_url,
    get_admin_base_url,
    get_snapshot_base_url,
    get_web_base_url,
)
from archivebox.core.setup_wizard import get_base_url_mismatch_context, get_setup_wizard_context
from archivebox.plugins.output_groups import display_plugin_name
from archivebox.plugins.discovery import (
    add_document_metadata,
    get_plugin_catalog,
    get_file_previewer,
    get_file_previewers,
    get_plugin_default_output_path,
    get_plugin_icon,
    get_plugin_icon_asset,
    get_plugin_icon_sprite,
    get_plugin_name,
    plugin_module,
    get_plugin_template,
    plugin_card_is_interactive,
    plugin_has_custom_full_response,
)

register = template.Library()
register.filter(can_manage_sharing)


def ui_color_scheme(context):
    """Use the same preference in the application and generated viewer documents."""
    from archivebox.config.common import get_request_config

    request = context.get("request")
    theme = "light"
    if request is not None and not context.get("STATIC_EXPORT"):
        # Replay subdomains can also set this preference. Accept only the two
        # literal colors and never copy a cookie value into CSS unchecked.
        preference = request.COOKIES.get("archivebox_ui_theme")
        if preference in ("light", "dark"):
            theme = preference
        else:
            theme = get_request_config(request).UI_THEME
            # Let WebViews choose before first paint, even for the file browser
            # and embedded previews that don't mount the native navigation.
            if theme == "light" and "ArchiveBoxNative/" in request.headers.get("User-Agent", ""):
                return "light dark"
    return theme


@register.simple_tag(takes_context=True)
def ui_theme(context):
    """Set the scheme before first paint, including file views rendered without context processors."""
    scheme = ui_color_scheme(context)
    return format_html('data-theme="{}" style="color-scheme: {}"', "dark" if scheme == "dark" else "light", scheme)


@register.simple_tag(takes_context=True)
def change_form_share(context):
    from django.urls import reverse
    from archivebox.core.permissions import PERMISSIONS_CHOICES, PERMISSIONS_META, normalize_permissions

    obj = context.get("original")
    request = context["request"]
    if obj is None:
        # Add and the Django admin forms submit visibility with the record.
        # There is no share URL or recipient list until the first save.
        adminform = context.get("adminform")
        form = adminform.form if adminform else context["form"]
        model = context["opts"].model_name if adminform else "crawl"
        if model not in {"crawl", "snapshot", "persona", "folder"}:
            return None
        key = "permissions_config" if "permissions_config" in form.fields else "permissions"
        if key not in form.fields:
            return None
        field = form[key]
        choices = adminform.model_admin.permission_choices if model == "folder" else PERMISSIONS_CHOICES
        value = normalize_permissions(field.value()) if field.value() else ""
        return {
            "mode": "persona" if model == "persona" else model + "s",
            "field": field.auto_id,
            "name": f"New {model}",
            "adding": True,
            "visibility": value,
            "label": dict(choices).get(value, "Crawl default"),
            "choices": [(key, label, PERMISSIONS_META[key][0]) for key, label in choices],
        }
    admin = context["adminform"].model_admin
    can_change = context["has_change_permission"]
    # Results inherit access from the snapshot. Use the snapshot admin's
    # permission check and endpoint even when editing an individual result.
    if obj._meta.model_name == "archiveresult":
        obj = obj.snapshot
        admin = admin.admin_site.get_model_admin(type(obj))
        can_change = admin.has_change_permission(request, obj)
    opts = obj._meta
    model = opts.model_name
    if model in {"snapshot", "folder", "crawl"}:
        if not can_change or not can_manage_sharing(obj, request.user):
            return None
        if model == "crawl":
            from archivebox.core.sidebar_crawls import _crawl_name

            name = _crawl_name({"label": obj.label, "seed": obj.urls[:512], "pk": obj.pk})
        else:
            name = (obj.title or obj.url) if model == "snapshot" else obj.name
        return {
            "mode": model + "s",
            "name": name,
            "url": reverse(f"admin:{opts.app_label}_{model}_set_permissions", args=[obj.pk]),
            "visibility": normalize_permissions(obj.permissions),
            "choices": admin.snapshot_permissions_choices(),
        }

    # These sidebar filters have no recipient grants. Link to the filtered
    # library without evaluating the query or copying grants to its matches.
    if model not in {"tag", "crawlschedule", "persona"}:
        return None
    if not (request.user.has_perm("core.view_snapshot") or request.user.has_perm("core.change_snapshot")):
        return None
    scope = "crawl_schedule" if model == "crawlschedule" else model
    if model == "crawlschedule":
        from archivebox.core.sidebar_schedules import _schedule_name

        name = _schedule_name({"urls": obj.template.urls, "schedule": obj.schedule, "pk": obj.pk})
    else:
        name = obj.name
    share = {
        "mode": "tags" if model == "tag" else scope,
        "name": name,
        "filter": reverse("admin:core_snapshot_changelist", query={scope: obj.pk}),
    }
    if model == "persona" and can_change:
        share["field"] = context["adminform"].form["permissions"].auto_id
        share["visibility"] = normalize_permissions(context["adminform"].form["permissions"].value())
        share["choices"] = [(value, label, PERMISSIONS_META[value][0]) for value, label in PERMISSIONS_CHOICES]
    return share


@register.simple_tag
def password_signup_enabled(request):
    # Use the same policy as the signup view, including startup settings.
    from allauth.account.adapter import get_adapter

    return get_adapter(request).is_open_for_signup(request)


register.filter("permission_icon", render_permission_icon)
register.filter("plugin_card_is_interactive", plugin_card_is_interactive)
register.filter("tag_color_style", tag_color_style)


@register.simple_tag
def snapshot_export_action(url, format):
    """Describe an export action without publishing a crawlable export URL."""
    parts = urlsplit(url)
    format = "rss" if format == "rss_public" else format
    return {
        "route": urlunsplit(parts._replace(path=parts.path[: -len(format)] + "{format}", query="")),
        "query": parts.query,
    }


@register.simple_tag(takes_context=True)
def snapshot_export_actions(context, export_urls):
    """Build each menu's own links, sharing only the script and static artwork."""
    from django.template import Context

    # Django includes push a new render context for every folder. Use the same
    # render-local scope as IncludeNode so every menu sees the first one's icons.
    render = context.render_context.dicts[0]
    first = snapshot_export_actions not in render
    labels = render.setdefault(snapshot_export_actions, {})
    menu = bool(context.get("export_menu") or context.get("export_caption"))
    user = getattr(context.get("request"), "user", None)
    authenticated = user and user.is_authenticated
    links = []
    for name, url in (export_urls or {}).items():
        if name == "rss" and (not user or not user.is_superuser or context.get("folder_readonly")):
            continue
        if (name, menu) not in labels:
            template = context.template.engine.get_template("core/snapshot_export_links.html#export_label")
            labels[name, menu] = template.render(Context({"format": name, "menu": menu}))
        # Scope, visibility and query strings can differ even on adjacent rows.
        # Anonymous visitors get an action descriptor without a crawlable href.
        action = snapshot_export_action(url, name)
        links.append(
            format_html(
                '<a {} data-export-route="{}" data-export-query="{}" data-export-format="{}"{} role="{}">{}</a>',
                format_html('href="{}"', url) if authenticated else mark_safe('tabindex="0"'),
                action["route"],
                action["query"],
                name,
                mark_safe(' data-private-feed="1" referrerpolicy="no-referrer" rel="noreferrer"') if name == "rss" else "",
                "menuitem" if menu else "link",
                labels[name, menu],
            ),
        )
    return {"first": first, "links": mark_safe("".join(links))}


@register.filter
def url_without_query(url):
    return urlunsplit(urlsplit(url)._replace(query="", fragment=""))


@register.simple_tag
def importer_providers():
    from archivebox.importers.catalog import get_importer_providers, get_importers

    # Keep the stack within the menu even when custom plugins add more providers.
    return [provider for provider in get_importer_providers(get_importers()) if provider["definition"].icon][:8]


@register.simple_tag(takes_context=True)
def plugin_page_head(context):
    """Let registered plugin apps contribute enabled UI integrations."""
    from django.apps import apps
    from django.utils.html import format_html_join
    from archivebox.config.common import get_config, get_request_config

    request = context.get("request")
    # Each app resolves its own schema; rendering a page head must not hydrate
    # binary/config settings for every capture plugin on public pages.
    config = (get_request_config(request) if request is not None else get_config(resolve_plugins=False)).model_dump(mode="json")
    fragments = []
    for app in apps.get_app_configs():
        render = getattr(app, "render_page_head", None)
        if not callable(render):
            continue
        try:
            fragments.append((render(request, config),))
        except Exception:
            logging.getLogger(__name__).exception("Unable to render plugin page head: %s", app.name)
    return format_html_join("\n", "{}", fragments)


_INITIAL_GRAPHEME = regex.compile(r"\X")
_FOLDER_EMOJI = regex.compile(r"\p{Extended_Pictographic}|\p{Regional_Indicator}|[0-9#*]\uFE0F?\u20E3")


@register.simple_tag
def folder_display_name(name: str) -> tuple[str, str]:
    """Split a leading emoji grapheme for the folder tree's initial HTML."""
    # These matches inspect one grapheme. Releasing the GIL for each tiny
    # match makes concurrent page renders wait to reacquire it twice per
    # folder, spending far more time handing off threads than matching text.
    first = _INITIAL_GRAPHEME.match(name, concurrent=False)
    if first and _FOLDER_EMOJI.search(first[0], concurrent=False):
        return first[0], name[first.end() :].lstrip()
    return "", name


@register.filter
def plugin_has_full_preview(name: str, path: str) -> bool:
    """Match the installed full card for this exact card output."""
    plugin = get_plugin_name(name)
    if not get_plugin_template(plugin, "full", fallback=False):
        return False
    if plugin_has_custom_full_response(plugin):
        # Custom renderers select individual outputs. Only declare the installed
        # full card for a matching path, never raw files from the same plugin.
        matches = getattr(plugin_module(plugin, "cards"), "matches_full_card", None)
        return callable(matches) and bool(matches(path))
    return True


# Thumbnail cards are clipped windows onto their content, never scroll areas.
# Apply inside the document too: parent overflow cannot constrain an iframe.
CARD_OVERFLOW_STYLE = (
    "<style>html,body{height:100%!important;min-height:0!important}"
    "html,body,body *{overflow:clip!important;scrollbar-width:none!important}</style>"
)


# Use the same document for the card iframe and full page in an export.
TITLEBAR_STYLE = "<style>body > header { display: none !important; }</style>"
CARD_TITLEBAR_STYLE = CARD_OVERFLOW_STYLE + TITLEBAR_STYLE
CARD_TITLEBAR_SCRIPT = (
    "<script>if(new URLSearchParams(location.search).get('titlebar')==='0')"
    f"document.head.insertAdjacentHTML('beforeend',{json.dumps(CARD_TITLEBAR_STYLE)})</script>"
)


@register.filter
def snapshot_url_text(url):
    """Emphasize the hostname while preserving the exact selectable URL."""
    url = str(url or "")
    match = re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:)?//([^/?#]*)", url)
    if not match:
        return escape(url)
    netloc = match[1]
    authority = netloc.rsplit("@", 1)[-1]
    start = match.start(1) + len(netloc) - len(authority)
    host_end = authority.find("]") + 1 if authority.startswith("[") else authority.find(":")
    hostname = authority[:host_end] if host_end > 0 else authority
    if hostname.lower().startswith("www."):
        start += 4
        hostname = hostname[4:]
    remainder = url[start + len(hostname) :]
    suffix = re.search(r"[?&#]", remainder)
    suffix_start = suffix.start() if suffix else len(remainder)
    prefix_class = " snapshot-url-web-prefix" if re.fullmatch(r"https?://(?:www\.)?", url[:start], flags=re.IGNORECASE) else ""
    return format_html(
        '<span class="snapshot-url-prefix{}">{}</span><span class="snapshot-url-domain">{}</span>'
        '<span class="snapshot-url-path">{}</span><span class="snapshot-url-suffix">{}</span>',
        prefix_class,
        url[:start],
        hostname,
        remainder[:suffix_start],
        remainder[suffix_start:],
    )


@lru_cache(maxsize=2048)
def _compiled_plugin_template(engine, source):
    # Plugin source is already cached by discovery. Keep its parsed template too,
    # just as Django's filesystem loader does, but render fresh request values.
    # Include the engine and source so reloads/settings changes cannot reuse a
    # template compiled with a different library configuration or old contents.
    return engine.from_string(source)


@register.simple_tag
def local_previewers():
    """Expose native format rules to ZIP members and offline exports without a server URL."""
    from archivebox.plugins.discovery import get_previewers

    return {name: patterns for name, (provider, _, patterns) in get_previewers().items() if provider == "base"}


def _restore_snapshot_metadata(values, name):
    """Head and header fragments read the same saved metadata on web-only nodes."""
    from django.conf import settings

    if "archive_remote" not in settings.STORAGES or not settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES:
        return
    from archivebox.storage.backends import valid_name
    from archivebox.storage.replay import recorded_replay_files

    # Limit cold reads to this plugin's primary output on the authorized
    # detail page. Only restore files when the replay cache can reclaim them.
    path = next((item["path"] for item in values["archiveresults"] if item["name"] == name), "")
    info = values["output_files"].get(path, {})
    limit = min(settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES, 256 * 1024)
    if info.get("plugin") != name or not valid_name(path) or not 0 < int(info.get("size") or 0) <= limit:
        return
    root = Path(values["output_dir"])
    if not (root / path).exists() and (lookup := recorded_replay_files(root)):
        try:
            lookup([path], restore=True)
        except OSError:
            # Optional metadata can still be uploading.
            pass


@register.simple_tag(takes_context=True)
def plugin_ui(context, plugin: str, slot: str | None = None):
    """Render a named plugin fragment, or discover all fragments for a UI slot."""
    from archivebox.plugins.discovery import plugin_module

    plugins = [plugin] if slot is not None else sorted(get_plugin_catalog())
    slot = slot if slot is not None else plugin
    fragments = []
    for name in plugins:
        try:
            source = get_plugin_template(name, slot, fallback=False)
            if not source:
                continue
            if getattr(context.get("request"), "archivebox_viewer_nonce", None):
                source = _viewer_template(source, context)
            values = context.flatten()
            module = plugin_module(name, "cards")
            prepare = getattr(module, "template_context", None)
            if prepare is not None:
                if slot in {"snapshot_head", "snapshot_header"} and not values.get("STATIC_EXPORT"):
                    _restore_snapshot_metadata(values, name)
                values.update(prepare(slot, values) or {})
            fragments.append(_compiled_plugin_template(template.engines["django"], source).render(values))
        except Exception:
            logging.getLogger(__name__).exception("Unable to render optional plugin UI: %s/%s", name, slot)
    return mark_safe("".join(fragments))


@register.simple_tag(takes_context=True)
def snapshot_viewer_results(context, cl):
    """Keep actions, rows and the next link on the same authorized page."""
    from django.utils.translation import gettext

    # The parent template unwinds its context before ASGI asks for the next
    # chunk. Preserve the already-issued CSRF token and request-bound forms.
    values = context.flatten()
    panel = context.template.engine.get_template("admin/change_list_panel.html#changelist_results")

    def render():
        cl.load_snapshot_results(values["request"])
        values["selection_note"] = gettext("0 of %(cnt)s selected") % {"cnt": len(cl.result_list)}
        return panel.render(template.Context(values))

    if defer := context.get("defer_viewer_form"):
        return mark_safe(defer(render))
    return mark_safe(render())


@register.simple_tag(takes_context=True)
def snapshot_list(context, page):
    """Render only the selected mode. Streamed pages supply just the new rows."""
    cl = context["cl"]
    if page is cl and cl.snapshot_view_plugin and cl.snapshot_cached_rows is not None:
        if defer := context.get("defer_snapshot_rows"):
            # One snapshot can expand into hundreds of cards. Insert the
            # finished HTML once, outside the nested admin template joins.
            return mark_safe(defer(lambda: cl.snapshot_cached_rows))
        return mark_safe(cl.snapshot_cached_rows)
    mode = cl.snapshot_views[cl.snapshot_view]
    source = mode["template"].read_text()
    compiled = _compiled_plugin_template(template.Engine.get_default(), source)
    with context.push(page=page, streaming=page is not cl):
        html = compiled.render(context)
    if page is cl and cl.snapshot_view_plugin and cl.snapshot_page_key and len(html) <= 2 * 1024 * 1024:
        from archivebox.core.snapshot_list_cache import save_snapshot_list

        save_snapshot_list(cl.snapshot_page_key, (cl.snapshot_page_ids, html, [obj.modified_at for obj in cl.result_list]))
    return mark_safe(html)


@register.simple_tag(takes_context=True, name="snapshot_related_files")
def snapshot_related_files_tag(context, page, plugins):
    """Keep one row per snapshot, including captures without structured files."""
    from archivebox.core.list_results_util import snapshot_articles, snapshot_related_files

    snapshots = list(page.result_list)
    links = snapshot_related_files(snapshots, plugins.strip().split(","), context, media=True)
    # Summary links follow the Articles grid's reader preference. Resolve
    # the whole page together without opening any saved documents.
    articles = snapshot_articles(snapshots)
    return [{"snapshot": obj, "output": articles.get(obj.pk), "related_files": json.dumps(links.get(obj.pk, {}))} for obj in snapshots]


@register.simple_tag(takes_context=True)
def snapshot_files(context, page, *, filetype=None, order_by="path", per_snapshot=None, related=""):
    """Batch metadata once, retaining native search order and deterministic ties."""
    from archivebox.core.list_results_util import snapshot_output_files, snapshot_related_files
    from archivebox.plugins.cards import file_references

    key = order_by.removeprefix("-")
    if key not in ("path", "size"):
        raise ValueError("Order snapshot files by path or size")
    selected = []
    outputs = snapshot_output_files(page.result_list, filetype=filetype)
    links = snapshot_related_files([obj for obj, files in outputs if files], related.strip().split(","), context) if related else {}
    for snapshot, files in outputs:
        candidates = list(file_references(snapshot, files, context, largest_only=per_snapshot == 1 and order_by == "-size"))
        if len(candidates) > 1:
            candidates.sort(key=lambda item: item["path"])
            if key != "path" or order_by.startswith("-"):
                candidates.sort(key=lambda item: item[key], reverse=order_by.startswith("-"))
        if not candidates:
            continue
        extras = {"snapshot": snapshot}
        files = links.get(snapshot.pk, {})
        if filetype == "paper":
            # One snapshot can have many papers. Use read-only badges to
            # avoid submitting multiple tag editors for the same snapshot.
            extras["date"] = page.model_admin.created_at_display(snapshot)
            extras["tags"] = page.model_admin.tags_badges(snapshot)
        if related:
            # The native search stream discards script tags, including
            # json_script. Use an autoescaped data attribute on the snapshot.
            extras["related_files"] = json.dumps(files)
        selected.extend({**item, **extras} for item in candidates[:per_snapshot])
    return selected


_TEXT_PREVIEW_EXTS = CODE_PREVIEW_EXTS + (".txt", ".csv", ".tsv", ".md")
_IMAGE_PREVIEW_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif")
_STATIC_URL_SAFE = "/@-._~!$&'()*+,;="

_VIDEO_FILE_EXTS = {
    ".mp4",
    ".webm",
    ".mkv",
    ".avi",
    ".mov",
    ".flv",
    ".wmv",
    ".m4v",
    ".mpg",
    ".mpeg",
    ".ts",
    ".m2ts",
    ".mts",
    ".3gp",
    ".3g2",
    ".ogv",
}

_AUDIO_FILE_EXTS = {
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
    ".flac",
    ".alac",
    ".aiff",
    ".wma",
    ".mka",
    ".ac3",
    ".eac3",
    ".dts",
}

_MEDIA_FILE_EXTS = _VIDEO_FILE_EXTS | _AUDIO_FILE_EXTS
_BROWSER_VIDEO_FILE_EXTS = {".mp4", ".webm", ".m4v", ".ogv"}
_BROWSER_AUDIO_FILE_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac"}


def _is_web_subdomain_alias(browser_url: str, configured_base_url: str) -> bool:
    """Hide the informational mismatch banner on the conventional public web alias.

    This is deliberately presentation-only: request routing and the restriction
    on state-changing requests continue to use the configured BASE_URL.
    """
    browser = urlparse(browser_url)
    configured = urlparse(configured_base_url)
    return (
        browser.scheme.lower() == configured.scheme.lower()
        and browser.hostname == f"web.{configured.hostname}"
        and browser.port == configured.port
    )


def _normalize_output_files(output_files: Any) -> dict[str, dict[str, Any]]:
    from abx_dl.output_files import OutputManifest

    return OutputManifest.from_value(output_files).as_mapping()


def _snapshot_id(value: Any) -> Any:
    from archivebox.core.models import Snapshot

    return value.id if isinstance(value, Snapshot) else value


def _coerce_output_file_size(value: Any) -> int | None:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return None


def _media_suffix(path: Path) -> str:
    # Only a partially downloaded MP4 has a known media type here. Leave
    # arbitrary .part files and individual fragment downloads alone.
    return ".mp4" if path.name.lower().endswith(".mp4.part") else path.suffix.lower()


def _count_media_files(result) -> int:
    try:
        output_files = _normalize_output_files(result.output_files or {})
    except (AttributeError, TypeError, ValueError):
        output_files = {}

    if output_files:
        return sum(1 for path in output_files if _media_suffix(Path(path)) in _MEDIA_FILE_EXTS)

    try:
        plugin_dir = Path(result.snapshot_dir) / result.plugin
    except (AttributeError, TypeError, ValueError):
        return 0

    if not plugin_dir.exists():
        return 0

    count = 0
    scanned = 0
    max_scan = 500
    for file_path in plugin_dir.rglob("*"):
        if scanned >= max_scan:
            break
        scanned += 1
        if not file_path.is_file():
            continue
        if _media_suffix(file_path) in _MEDIA_FILE_EXTS:
            count += 1
    return count


def _list_media_files(result, *, include_filesystem_fallback=True) -> list[dict]:
    media_files: list[dict] = []
    try:
        plugin_dir = Path(result.snapshot_dir) / result.plugin if include_filesystem_fallback else None
    except (AttributeError, TypeError, ValueError):
        return media_files

    output_files = result.output_file_map()
    candidates: list[tuple[Path, int | None]] = []
    if output_files:
        for path, metadata in output_files.items():
            rel_path = Path(path)
            if _media_suffix(rel_path) in _MEDIA_FILE_EXTS:
                candidates.append((rel_path, _coerce_output_file_size(metadata.get("size"))))

    if not candidates and plugin_dir is not None and plugin_dir.exists():
        scanned = 0
        max_scan = 2000
        for file_path in plugin_dir.rglob("*"):
            if scanned >= max_scan:
                break
            scanned += 1
            if not file_path.is_file():
                continue
            if _media_suffix(file_path) in _MEDIA_FILE_EXTS:
                try:
                    rel_path = file_path.relative_to(plugin_dir)
                except ValueError:
                    continue
                try:
                    size = file_path.stat().st_size
                except OSError:
                    size = None
                candidates.append((rel_path, size))

    for rel_path, size in candidates:
        if callable(getattr(result, "output_file_path", None)):
            href = result.output_file_path(str(rel_path), output_file_map=output_files)
        else:
            metadata = output_files.get(str(rel_path)) or {}
            href = str(rel_path) if metadata.get("root_relative") else str(Path(result.plugin) / rel_path)
        if not href:
            continue
        suffix = _media_suffix(rel_path)
        media_type = "video" if suffix in _VIDEO_FILE_EXTS else "audio"
        media_files.append(
            {
                "name": rel_path.name,
                "path": href,
                "size": size,
                "media_type": media_type,
                "is_video": media_type == "video",
                "is_audio": media_type == "audio",
                "is_browser_playable": suffix in _BROWSER_VIDEO_FILE_EXTS or suffix in _BROWSER_AUDIO_FILE_EXTS,
            },
        )

    media_files.sort(
        key=lambda item: (
            0 if item["is_video"] and item["is_browser_playable"] else 1 if item["is_audio"] and item["is_browser_playable"] else 2,
            -int(item.get("size") or 0),
            item["name"].lower(),
        ),
    )
    return media_files


def _is_text_preview_path(raw_output_path: str | None) -> bool:
    return (raw_output_path or "").lower().endswith(_TEXT_PREVIEW_EXTS)


def _is_image_preview_path(raw_output_path: str | None) -> bool:
    return (raw_output_path or "").lower().endswith(_IMAGE_PREVIEW_EXTS)


def _is_root_snapshot_output_path(raw_output_path: str | None) -> bool:
    normalized = str(raw_output_path or "").strip().lower()
    return normalized in ("", ".", "./", "/", "index.html", "index.json")


def _static_snapshot_base_url(context, snapshot) -> str:
    start_dir = Path(context["STATIC_EXPORT_DIR"])
    output_dir = (
        Path(context["STATIC_EXPORT_ROOT"]) / snapshot.static_archive_path
        if context.get("STATIC_EXPORT_ROOT")
        else Path(snapshot.output_dir)
    )
    relative_path = os.path.relpath(output_dir, start=start_dir).replace(os.sep, "/")
    if relative_path == ".":
        return "."
    return f"./{quote(relative_path, safe=_STATIC_URL_SAFE)}"


def _snapshot_base_url_for_context(context, snapshot) -> str:
    if context.get("STATIC_EXPORT"):
        return _static_snapshot_base_url(context, snapshot)
    return get_snapshot_base_url(
        str(_snapshot_id(snapshot)),
        request=context.get("request"),
        config=context.get("CONFIG"),
    )


def _snapshot_url_for_context(context, snapshot, path: str = "") -> str:
    if not context.get("STATIC_EXPORT"):
        path_part, separator, query = str(path or "").partition("?")
        url = build_snapshot_url(
            str(_snapshot_id(snapshot)),
            path_part,
            request=context.get("request"),
            config=context.get("CONFIG"),
        )
        return f"{url}?{query}" if separator else url

    base_url = _static_snapshot_base_url(context, snapshot)
    raw_path = str(path or "")
    if not raw_path:
        return base_url
    path_part, separator, query = raw_path.lstrip("/").partition("?")
    quoted_path = quote(path_part, safe=_STATIC_URL_SAFE)
    suffix = f"?{query}" if separator else ""
    return f"{base_url.rstrip('/')}/{quoted_path}{suffix}"


def _build_snapshot_preview_url(
    snapshot_id: str,
    path: str = "",
    request=None,
    config=None,
    plugin: str = "",
    base_url: str | None = None,
) -> str:
    if path == "about:blank":
        return path
    if _is_root_snapshot_output_path(path):
        return (
            f"{base_url.rstrip('/')}/index.jsonl"
            if base_url
            else build_snapshot_files_url(str(snapshot_id), request=request, config=config)
        )
    if base_url:
        path_part, separator, query = str(path).lstrip("/").partition("?")
        url = f"{base_url.rstrip('/')}/{quote(path_part, safe=_STATIC_URL_SAFE)}"
        if separator:
            url = f"{url}?{query}"
    else:
        path_part, separator, query = str(path).partition("?")
        url = build_snapshot_url(str(snapshot_id), path_part, request=request, config=config)
        if separator:
            url = f"{url}?{query}"
    path_parts = Path(path).parts
    plugin = get_plugin_name(plugin) if plugin else (path_parts[0] if len(path_parts) > 1 else "")
    file_view = get_file_previewer(path_part)
    has_plugin_preview = file_view or (plugin and get_plugin_template(plugin, "full", fallback=False))
    if not (_is_text_preview_path(path) or _is_image_preview_path(path) or has_plugin_preview):
        return url
    separator = "&" if "?" in url else "?"
    # A card can reference a file saved by another plugin. In that case
    # preview the file itself, leaving the owning card's gallery distinct.
    if plugin and len(path_parts) > 1 and get_plugin_name(path_parts[0]) != plugin and not file_view:
        return f"{url}{separator}preview=1&raw=1"
    # Preserve an extractor's own primary card when another plugin also
    # offers a file previewer. The file browser selects the latter directly.
    if (
        file_view
        and file_view[0] != plugin
        and plugin
        and path_part == get_plugin_default_output_path(plugin)
        and get_plugin_template(plugin, "full", fallback=False)
    ):
        return f"{url}{separator}preview=1&card={quote(plugin, safe='')}"
    return f"{url}{separator}preview=1"


def _render_text_preview(plugin: str, icon_html: str, snippet: str, *, plain: bool = False) -> str:
    plugin_attr = escape(plugin or "")
    plugin_label = escape(display_plugin_name(plugin))
    escaped = escape(snippet)
    plain_class = " plain" if plain else ""
    return (
        f'<div class="thumbnail-text{plain_class}" data-plugin="{plugin_attr}">'
        f'<div class="thumbnail-text-header">'
        f'<span class="thumbnail-compact-icon">{icon_html}</span>'
        f'<span class="thumbnail-text-title">{plugin_label}</span>'
        f"</div>"
        f'<pre class="thumbnail-text-pre">{escaped}</pre>'
        f"</div>"
    )


def _render_fallback_card(plugin: str, icon_html: str, fallback_label: str) -> str:
    plugin_attr = escape(plugin or "")
    plugin_label = escape(display_plugin_name(plugin))
    fallback_attr = escape(fallback_label)
    return (
        f'<div class="thumbnail-compact" data-plugin="{plugin_attr}">'
        f'<span class="thumbnail-compact-icon">{icon_html}</span>'
        f'<span class="thumbnail-compact-label">{plugin_label}</span>'
        f'<span class="thumbnail-compact-meta">{fallback_attr}</span>'
        f"</div>"
    )


def _render_text_file_preview(snapshot_dir: str | Path | None, raw_output_path: str | None, plugin: str, icon_html: str) -> str | None:
    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    if not snapshot_dir or not raw_output_path:
        return None
    try:
        relative = Path(raw_output_path)
        if relative.is_absolute():
            relative = relative.relative_to(snapshot_dir)
        # Read the checked inode directly; existence/type probes followed by a
        # second pathname open both duplicate remote I/O and introduce a race.
        with resolve_contained_file(Path(snapshot_dir), relative) as (source, _info), source.open("rb") as handle:
            raw = handle.read(4096)
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        lines = text.splitlines()[:6]
        snippet = "\n".join(lines)
        return _render_text_preview(plugin, icon_html, snippet, plain=relative.suffix.lower() == ".txt")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


@register.filter(name="split")
def split(value, separator: str = ","):
    return (value or "").split(separator)


@register.filter(name="index")
def index(value, position):
    try:
        return value[int(position)]
    except (IndexError, TypeError, ValueError):
        return None


@register.filter
def file_size(num_bytes: float, decimal_places: int = 1) -> str:
    return printable_filesize(num_bytes, decimal_places)


@register.filter
def grid_file_size(num_bytes: float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    return printable_filesize(num_bytes)


@register.filter
def intcomma(value: int | str | None) -> str:
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return str(value or "")


@register.filter
def compact_count(value: int | str | None) -> str:
    """Keep the mobile button narrow; full counts remain in its menu and label."""
    count = int(value or 0)
    if count < 1000:
        return str(count)
    if count < 10000:
        return f"{((count + 99) // 100) / 10:g}k"
    if count < 999500:
        return f"{(count + 500) // 1000}k"
    return f"{((count + 50000) // 100000) / 10:g}M"


@register.inclusion_tag("admin/snapshots_grid.html", takes_context=True, name="snapshots_grid")
def result_list(context, cl, *, filetype=None, related=""):
    """Render the first grid cards from the same hydrated page as the rest."""
    from django.template.loader import render_to_string

    from archivebox.core.settings_stream import FIRST_SNAPSHOT_ROWS

    request = context.get("request")
    config = request.__dict__.get("archivebox_config") if request is not None else context.get("CONFIG")
    results = cl.result_list
    outputs = {}
    related_files = {}
    if filetype == "article":
        from archivebox.core.list_results_util import snapshot_articles, snapshot_related_files

        outputs = snapshot_articles(results)
        results = [obj for obj in results if obj.pk in outputs]
        # The list only needs declared preview URLs. Read saved metadata on
        # demand in the browser so offscreen cards never touch archive storage.
        if related:
            related_files = snapshot_related_files(results, related.split(","), context)
        # Plugin views normally skip the standard grid's favicon and progress batch.
        cl.attach_archiveresult_summaries(results, grid=True)
    if config is not None:
        for obj in results:
            obj._runtime_config = config

    def cards(rows):
        return [
            {
                "snapshot": obj,
                "output": outputs.get(obj.pk),
                "related_files": related_files.get(obj.pk),
                "date": cl.model_admin.created_at_display(obj),
                "tags": cl.model_admin.tags_inline(obj),
                "status": cl.model_admin.status_with_progress(obj) if obj.status != "sealed" else "",
                "favicon": cl.model_admin._get_favicon_data(obj),
            }
            for obj in rows
        ]

    values = {"cl": cl, "num_sorted_fields": 0, "request": request, "CONFIG": config}
    if defer := context.get("defer_snapshot_rows"):
        # Cards have fixed geometry. Unlike the table, no trailing tag or
        # status can change the size of the first row after it paints.
        def remaining_cards():
            return render_to_string("admin/snapshots_grid.html#snapshot_cards", {**values, "results": cards(results[FIRST_SNAPSHOT_ROWS:])})

        return {**values, "results": cards(results[:FIRST_SNAPSHOT_ROWS]), "snapshot_row_boundary": defer(remaining_cards)}
    return {**values, "results": cards(results)}


_HIGH_MEMORY_THRESHOLD_PCT = 95.0
_HIGH_LOAD_MULTIPLE = 3  # 15-min loadavg > 3 * cpu_count
_HEALTH_CHECK_INTERVAL_SECONDS = 30
_health_cache: dict = {"checked_at": 0.0, "stats": {}}


def _machine_health_stats() -> dict:
    """Cached wrapper around the Machine-admin stats util.

    The Machine list/change pages already render disk / mem / load via
    ``archivebox.machine.detect.get_host_stats()`` — we reuse the same call so
    the banner thresholds line up 1:1 with what's shown on /admin/machine/.
    Cached for 30s because the inclusion tag fires on every page render and
    ``get_host_stats`` shells into several psutil probes.
    """
    import time

    now = time.monotonic()
    if _health_cache["stats"] and (now - _health_cache["checked_at"]) < _HEALTH_CHECK_INTERVAL_SECONDS:
        return _health_cache["stats"]

    try:
        from archivebox.machine.detect import get_host_stats

        stats = get_host_stats() or {}
    except (ImportError, RuntimeError, TypeError, ValueError):
        stats = {}

    _health_cache["checked_at"] = now
    _health_cache["stats"] = stats
    return stats


@register.simple_tag
def admin_migration_notice(request, defer_layout=False):
    from django.db import DatabaseError
    from archivebox.misc.checks import migration_notice

    if request.user.is_staff:
        try:
            read_only = bool(getattr(request, "migration_warning", ""))
            status = migration_notice(read_only=read_only, admin=True, defer_layout=defer_layout)
            from archivebox.progressmonitor.collection import collection_summary

            # Reuse the live header's totals. Never start an aggregate while
            # even an ordinary SELECT might queue behind DDL.
            summary = (collection_summary(request.user, refresh=not read_only) or {}) if request.user.is_superuser else {}
            status["nodes"] = summary.get("nodes", {})
            fs = summary.get("migration") or {}
            stages = []
            if status.get("updating"):
                stages.append(dict(label="DB is migrating", running=True, meter="Database migration", sample=status.copy()))
            elif read_only and not status.get("schema"):
                stages.append(dict(label="Database", value=status["db"]))

            # Old layouts can sit idle indefinitely. Only the superuser's live
            # collection samples can establish movement. Never infer it from a
            # layout mismatch or replay storage progress during database work.
            versions = status.get("versions") or fs.get("layouts")
            target = status["target"]
            if request.user.is_superuser and not read_only and not status.get("action") and versions and versions not in ("empty", target):
                stages.append(
                    dict(
                        label="Upgrading storage",
                        source=versions.removesuffix("–" + target),
                        value=target,
                        detail=status["layouts"],
                        filesystem=True,
                        running=True,
                        meter="Upgrading storage",
                        sample=fs,
                    ),
                )
            if not stages and not status.get("action"):
                return ""
            status["stages"] = stages
            return status
        except (DatabaseError, OSError):
            # A concurrent schema change can interrupt the version lookup.
            pass
    return ""


@register.inclusion_tag("system_warnings_banner.html", takes_context=True)
def system_warnings_banner(context):
    """Render the top-of-page warning banner for one of the conditions below,
    in priority order (highest first):

    1. ``mode="unconfigured"``— ``BASE_URL`` is empty and the operator has
       not selected safe single-domain routing. That mode intentionally uses
       each device's connection address, including LAN and Tailscale IPs.
    2. ``mode="base_url_mismatch"`` — the browser reached ArchiveBox through
       an origin that differs from the configured canonical ``BASE_URL``.
    3. ``mode="unsafe"``      — ``SERVER_SECURITY_MODE`` explicitly enables
       a lower-security replay mode.
    4. ``mode="low_disk"``    — ``DATA_DIR`` has <1 GiB free; new archive
       jobs wait for free space.
    5. ``mode="high_memory"`` — virtual memory utilization at/above 95%; the
       host is one OOM-kill from a crash.
    6. ``mode="high_load"``   — 15-minute load average exceeds 3 × CPU count
       (the kernel's own sustained-load EMA, so no rolling buffer of ours is
       needed).

    A read-only upgrade takes priority on every page. Otherwise,
    config/security warnings come first because they affect correctness +
    security and need explicit operator action; host-health warnings come
    after and reuse ``machine.detect.get_host_stats`` (the same function that
    populates the Machine admin page), cached for 30s.
    """
    if warning := getattr(context.get("request"), "migration_warning", ""):
        from django.db import DatabaseError
        from archivebox.misc.checks import migration_counters
        from archivebox.misc.db import migration_in_progress

        # Reuse the admin bar's sample. Public pages only need the ETA,
        # never migration names, hostnames, row counts or snapshot queries.
        status = context.get("migration_notice")
        if not status:
            try:
                status = migration_counters(migration_in_progress(details=True))
            except (DatabaseError, OSError):
                status = {}
        return {"mode": "read_only", "warning": warning, "eta": status.get("eta")}
    if context.get("first_admin_setup"):
        return {"mode": ""}

    config = context.get("CONFIG")
    if config is None:
        from archivebox.config.common import get_config, get_request_config

        request = context.get("request")
        config = get_request_config(request) if request is not None else get_config(resolve_plugins=False)

    # Request routing resolves "auto" to safe single-domain replay on a public
    # host. That effective policy is not an operator's completed setup choice.
    configured_mode = getattr(context.get("request"), "_archivebox_config_security_mode", config.SERVER_SECURITY_MODE)
    if not config.BASE_URL and configured_mode != "safe-onedomain-nojsreplay":
        return get_setup_wizard_context(context.get("request"), config, storage=context.get("storage"))
    mismatch = get_base_url_mismatch_context(context.get("request"), config)
    if mismatch and not _is_web_subdomain_alias(mismatch["browser_url"], mismatch["configured_base_url"]):
        return mismatch
    if config.IS_LOWER_SECURITY_MODE:
        return {"mode": "unsafe"}

    return machine_health_warning(_machine_health_stats())


def machine_health_warning(stats):
    from archivebox.machine.detect import LOW_DISK_THRESHOLD_GB

    free_gb = stats.get("disk_data_free_gb")
    if isinstance(free_gb, (int, float)) and free_gb < LOW_DISK_THRESHOLD_GB:
        return {"mode": "low_disk", "free_gb": f"{free_gb:.2f}"}

    mem_pct = stats.get("mem_virt_used_pct")
    if isinstance(mem_pct, (int, float)) and mem_pct >= _HIGH_MEMORY_THRESHOLD_PCT:
        return {"mode": "high_memory", "mem_pct": f"{mem_pct:.1f}"}

    cpu_load = stats.get("cpu_load") or ()
    cpu_count = stats.get("cpu_count") or 1
    # ``cpu_load`` is the (1min, 5min, 15min) tuple from psutil.getloadavg();
    # we take the 15-min figure because the operator's threshold was
    # "sustained for 15min" and the kernel already maintains that EMA.
    load_15 = cpu_load[2] if isinstance(cpu_load, (list, tuple)) and len(cpu_load) >= 3 else None
    if isinstance(load_15, (int, float)) and load_15 > _HIGH_LOAD_MULTIPLE * cpu_count:
        if os.environ.get("UI_SCREENSHOT_HIDE_HIGH_LOAD_WARNING") == "1":
            return {"mode": ""}
        return {
            "mode": "high_load",
            "load_15": f"{load_15:.2f}",
            "cpu_count": cpu_count,
            "load_threshold": _HIGH_LOAD_MULTIPLE * cpu_count,
        }

    return {"mode": ""}


@register.simple_tag(takes_context=True)
def url_replace(context, **kwargs):
    dict_ = context["request"].GET.copy()
    for key, value in kwargs.items():
        dict_[key] = value
    return dict_.urlencode()


@register.simple_tag(takes_context=True)
def admin_base_url(context) -> str:
    return get_admin_base_url(request=context.get("request"), config=context.get("CONFIG"))


@register.simple_tag(takes_context=True)
def web_base_url(context) -> str:
    return get_web_base_url(request=context.get("request"), config=context.get("CONFIG"))


@register.simple_tag(takes_context=True)
def static_export_root_url(context) -> str:
    if not context.get("STATIC_EXPORT"):
        return ""
    relative_path = os.path.relpath(context.get("STATIC_EXPORT_ROOT", CONSTANTS.DATA_DIR), start=Path(context["STATIC_EXPORT_DIR"]))
    relative_path = relative_path.replace(os.sep, "/")
    return "./" if relative_path == "." else f"{quote(relative_path, safe=_STATIC_URL_SAFE)}/"


@register.simple_tag(takes_context=True)
def snapshot_base_url(context, snapshot) -> str:
    return _snapshot_base_url_for_context(context, snapshot)


@register.simple_tag(takes_context=True)
def snapshot_detail_url(context, snapshot, output=None) -> str:
    """Use the live detail route or the exported index for offline captures."""
    if context.get("STATIC_EXPORT"):
        return _snapshot_url_for_context(context, snapshot, "index.html")
    # Playlists and threads can repeat the same detail URL many times.
    # Share the normal list's per-request cache across all their entries.
    cl = context.get("cl")
    if getattr(cl, "snapshot_views", None):
        url = cl.model_admin.get_snapshot_view_url(snapshot)
    else:
        url = build_snapshot_detail_url(snapshot, request=context.get("request"), config=context.get("CONFIG"))
    # snapshot_results defers potentially large text outputs. Only a link to a
    # specific result needs its declared path before embed_path falls back to
    # another file in the manifest (e.g. a README instead of the repository).
    if output and "output_str" in output.get_deferred_fields():
        output.refresh_from_db(fields=["output_str"])
    if output and (path := output.embed_path()):
        return f"{url}?header=collapsed#{quote(path)}"
    return url


@register.simple_tag(takes_context=True)
def snapshot_url(context, snapshot, path: str = "") -> str:
    # Directory cards also need a real index when opened offline. Generate
    # only explicitly linked folders, never recursively scan every capture.
    if path and path.endswith("/") and (render_directory := context.get("STATIC_DIRECTORY_INDEX")):
        render_directory(path)
    return _snapshot_url_for_context(context, snapshot, path)


@register.simple_tag(takes_context=True)
def snapshot_files_url(context, snapshot, path: str = "") -> str:
    if context.get("STATIC_EXPORT"):
        # "Other files" links name individual folders. Only the snapshot root
        # and folders missing from a partial export need the manifest.
        if path and (render_directory := context.get("STATIC_DIRECTORY_INDEX")):
            if index := render_directory(path):
                return _snapshot_url_for_context(context, snapshot, index)
        return _snapshot_url_for_context(context, snapshot, "index.jsonl")
    return build_snapshot_files_url(
        str(_snapshot_id(snapshot)),
        path,
        request=context.get("request"),
        config=context.get("CONFIG"),
    )


@register.simple_tag(takes_context=True)
def snapshot_zip_url(context, snapshot, path: str = "") -> str:
    if context.get("STATIC_EXPORT"):
        return ""
    return build_snapshot_zip_url(
        str(_snapshot_id(snapshot)),
        path,
        request=context.get("request"),
        config=context.get("CONFIG"),
    )


@register.simple_tag(takes_context=True)
def snapshot_role_output_url(context, snapshot, role: str, fallback_to_default: bool = False) -> str:
    url_cache = snapshot.__dict__.setdefault("_snapshot_role_output_url_cache", {})
    cache_key = (
        role,
        bool(context.get("STATIC_EXPORT")),
        str(context.get("STATIC_EXPORT_DIR") or ""),
        fallback_to_default,
    )
    if cache_key in url_cache:
        return url_cache[cache_key]

    from archivebox.plugins.discovery import get_snapshot_role_names

    if context.get("STATIC_EXPORT"):
        output_path = None
        for plugin in get_snapshot_role_names(role):
            output_path = snapshot.plugin_output_path(plugin)
            if output_path:
                break
        url_cache[cache_key] = _snapshot_url_for_context(context, snapshot, output_path) if output_path else ""
    else:
        url_cache[cache_key] = build_snapshot_role_output_url(
            snapshot,
            role,
            request=context.get("request"),
            config=context.get("CONFIG"),
            fallback_to_default=fallback_to_default,
        )
    return url_cache[cache_key]


@register.simple_tag(takes_context=True)
def snapshot_result_file_url(context, snapshot, result, path: str, preview: bool = False, file_preview: bool = False) -> str:
    """Build a saved-file URL from one ArchiveResult declaration."""
    try:
        # Full cards call this once per saved file. Normalize each manifest
        # once in this render, not once per URL (quadratic for large captures).
        # Retain the row alongside its map so identity keys cannot be reused;
        # neither runner-owned rows nor subsequent renders inherit this cache.
        manifests = context.render_context.setdefault("archivebox_output_file_maps", {})
        key = id(result)
        if key not in manifests:
            manifests[key] = (result, result.output_file_map())
        manifest = manifests[key][1]
        output_path = result.output_file_path(path, output_file_map=manifest)
        if not output_path and path == "screenshot.png":
            from archivebox.plugins.discovery import get_screenshot_filenames

            # Older cards request the original viewport by its PNG name.
            # Keep it separate from the numbered pages in the same manifest.
            if get_screenshot_filenames(result.plugin):
                output_path = result.output_file_path("screenshot.jpg", output_file_map=manifest)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return ""
    if not output_path:
        return ""
    if file_preview and context.get("STATIC_EXPORT"):
        if portable := context.get("STATIC_FILE_PREVIEW_PATHS", {}).get(output_path):
            return _snapshot_url_for_context(context, snapshot, portable)
    if preview or file_preview:
        return snapshot_preview_url(context, snapshot, output_path, result)
    request = context.get("request")
    if request and request.GET.get("_abx_thumbnail") == "1" and not context.get("STATIC_EXPORT") and _is_image_preview_path(output_path):
        # Keep the plugin's image selection and fallback order. Only list
        # cards need a reduced representation of the saved file.
        return _snapshot_url_for_context(context, snapshot, output_path + "?thumbnail=1")
    return _snapshot_url_for_context(context, snapshot, output_path)


@register.simple_tag(takes_context=True)
def snapshot_thumbnail(context, snapshot, admin=False, width="100px", height="100px", defer_preview=False):
    from django.template.loader import render_to_string
    from django.urls import reverse

    from archivebox.plugins.output_groups import snapshot_thumbnail_image_paths, snapshot_thumbnail_result

    # List pages pick the card with their batch of results (list_results_util).
    cache_key = "_snapshot_thumbnail_image_paths" if admin else "_snapshot_thumbnail_result"
    precomputed = cache_key in snapshot.__dict__
    results = () if precomputed else snapshot.__dict__.get("_snapshot_card_results")
    if results is None:
        results = snapshot.__dict__.get("_admin_output_results")
    if results is None:
        results = snapshot.__dict__.get("_admin_archiveresults")
    if results is None:
        results = snapshot.__dict__.get("_prefetched_objects_cache", {}).get("archiveresult_set")
    if results is None:
        from archivebox.plugins.discovery import get_snapshot_role_names, get_snapshot_thumbnail_image_names

        names = get_snapshot_thumbnail_image_names(screenshots_only=True) if admin else get_snapshot_role_names("thumbnail")
        results = snapshot.archiveresult_set.filter(plugin__in=names).only(
            "id",
            "snapshot_id",
            "plugin",
            "status",
            "output_str",
            "output_json",
            "output_files",
            "output_size",
        )

    try:
        host = urlparse(snapshot.url).hostname or "Archive"
    except ValueError:
        host = "Archive"
    host = host.removeprefix("www.")
    hue = int(hashlib.sha256(host.encode()).hexdigest()[:6], 16) % 360
    card, images = None, ()
    if admin:
        paths = snapshot.__dict__[cache_key] if precomputed else snapshot_thumbnail_image_paths(results, screenshots_only=True)
        # Reuse the authenticated image endpoint so all thumbnails share the
        # admin connection, including images belonging to private snapshots.
        images = tuple(
            _version_card_url(
                context,
                snapshot,
                reverse("admin:core_snapshot_preview", args=(snapshot.pk, plugin, path.removeprefix(f"{plugin}/")), query={"thumbnail": 1}),
            )
            for plugin, path in paths
        )
    else:
        # Only select materialized cards. A partial archive may be missing
        # the preferred thumbnail but still have another usable viewer.
        if context.get("STATIC_EXPORT") and "STATIC_CARD_PATHS" in context:
            available = [result for result in results if result.pk in context["STATIC_CARD_PATHS"]]
            card = snapshot_thumbnail_result(available) or next(iter(available), None)
        else:
            card = snapshot.__dict__[cache_key] if precomputed else snapshot_thumbnail_result(results)
    return mark_safe(
        render_to_string(
            "core/snapshot_thumbnail.html",
            {
                **context.flatten(),
                "card_result": card,
                "card_modified_at": snapshot.modified_at,
                "card_is_thumbnail": True,
                "thumbnail_admin": admin,
                "live": not context.get("STATIC_EXPORT") and snapshot.status in {"queued", "started"} and snapshot.pk,
                "defer_preview": defer_preview,
                "thumbnail_src": images[0] if images else "",
                "thumbnail_fallbacks": "\n".join(images[1:]),
                "host": host,
                "initial": host[:1].upper(),
                "hue": hue,
                "width": width,
                "height": height,
            },
        ),
    )


@register.simple_tag(takes_context=True)
def snapshot_index_rows(context, links) -> str:
    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.models import Snapshot
    from archivebox.core.settings_stream import FIRST_SNAPSHOT_ROWS

    # Render inside the stream so deferred rows don't delay the first paint.
    # One request shares the icon templates across all public rows.
    admin = SnapshotAdmin(Snapshot, archivebox_admin)
    admin.request = context["request"]

    def render(rows):
        return "".join(snapshot_index_row(context, link, files=admin.files(link)) for link in rows)

    if defer := context.get("defer_snapshot_rows"):
        # Django pops the request context after rendering the page. Keep it
        # available so later rows build the same detail and replay URLs.
        context = context.new(context.flatten())
        return mark_safe(render(links[:FIRST_SNAPSHOT_ROWS]) + defer(lambda: render(links[FIRST_SNAPSHOT_ROWS:])))
    return mark_safe(render(links))


@register.simple_tag(takes_context=True)
def snapshot_index_row(context, link, files=None) -> str:
    detail_url = snapshot_detail_url(context, link)

    status = getattr(link, "status", None) or "unknown"
    bookmarked_at = getattr(link, "bookmarked_at", None)
    timestamp = getattr(link, "timestamp", "")
    if bookmarked_at:
        bookmarked_at = timezone.localtime(bookmarked_at)
        date_text = bookmarked_at.strftime("%Y-%m-%d")
        time_text = bookmarked_at.strftime("%H:%M")
        sort_value = str(bookmarked_at.timestamp())
        title_time = f"Bookmarked: {bookmarked_at} ({timestamp})"
    else:
        date_text = ""
        time_text = ""
        sort_value = ""
        title_time = f"Bookmarked: ({timestamp})"

    url = getattr(link, "url", "") or ""
    title = unescape(getattr(link, "title", "") or "")
    title_text = title or url
    tags_str = link.tags_str() if callable(getattr(link, "tags_str", None)) else getattr(link, "tags_str", "")
    tag_html = "".join(
        f'<span class="snapshot-tag" style="{tag_color_style(tag)}" title="{escape(tag)}">{escape(tag)}</span>'
        for tag in (tags_str or "").split(",")
        if tag
    )
    if tag_html:
        tag_cell = f'<span class="snapshot-tags">{tag_html}</span>'
    else:
        tag_cell = '<span class="empty-value">...</span>'

    num_outputs = int(getattr(link, "num_outputs", 0) or 0)
    status_html = f'<span class="snapshot-status">{escape(status)}</span>'
    if files is not None:
        icons = files
        if status == "started":
            status_html = link.progress_bar(link._icons_progress_stats)
    elif context.get("STATIC_EXPORT") and callable(getattr(link, "icons", None)):
        icons = link.icons(path=quote(link.static_archive_path, safe=_STATIC_URL_SAFE), prefix="./", quote_paths=True)
    else:
        icons = link.icons() if callable(getattr(link, "icons", None)) else getattr(link, "icons", "")
    icons_cell = str(icons) if icons else '<span class="empty-value">...</span>'
    archive_size = int(getattr(link, "archive_size", 0) or 0)
    size_cell = file_size(archive_size) if archive_size else '<span class="empty-value">...</span>'
    output_plural = "" if num_outputs == 1 else "s"
    files_url = snapshot_files_url(context, link)

    defer_preview = files is not None
    preview_html = snapshot_thumbnail(context, link, defer_preview=defer_preview)

    if "_public_list_icon_paths" in link.__dict__:
        favicon_urls = [_snapshot_url_for_context(context, link, path) for path in (link._public_list_icon_paths or ())]
    else:
        favicon_url = snapshot_role_output_url(context, link, "list_icon")
        favicon_urls = [favicon_url] if favicon_url else []
    if not favicon_urls and not context.get("STATIC_EXPORT") and (icon := domain_favicon_url(url)):
        favicon_urls.append(icon)
    if favicon_urls:
        favicon_html = (
            f'<img src="{escape(favicon_urls[0])}" '
            f'data-fallbacks="{escape(",".join(favicon_urls[1:]))}" '
            'onerror="nextPublicSnapshotPreview(this)" '
            'class="link-favicon" alt="" decoding="async" loading="lazy">'
        )
        if defer_preview:
            # Stream fragments are parsed by JavaScript, not navigated to as
            # documents. Their noscript children would become live media.
            no_script = "" if context.get("search_fragment") else f"<noscript>{favicon_html}</noscript>"
            favicon_html = (
                '<span class="snapshot-favicon-slot" aria-hidden="true">'
                f"<template data-public-snapshot-media>{favicon_html}</template>{no_script}</span>"
            )
    else:
        favicon_html = '<span class="link-favicon link-favicon-empty" aria-hidden="true"></span>'

    html = f"""
<tr class="snapshot-row status-{escape(status)}" data-snapshot-id="{escape(str(getattr(link, "pk", timestamp)))}">
    <td class="snapshot-time" title="{escape(title_time)}" data-sort="{escape(sort_value)}">
        <a href="{escape(detail_url)}">
            <span>{escape(date_text)}</span>
            <small>{escape(time_text)}</small>
        </a>
    </td>
    <td class="snapshot-preview-cell">
        <a href="{escape(detail_url)}" title="Open archived snapshot" aria-label="Open archived snapshot: {escape(title_text)}">
            {preview_html}
        </a>
    </td>
    <td class="snapshot-title-cell" title="{escape(title or url)}">
        <div class="snapshot-title-line">
            <a href="{escape(detail_url)}" class="snapshot-title">
                {escape(Truncator(title_text).chars(110) if title_text != url else url)}
            </a>
        </div>
        <a href="{escape(url)}" class="snapshot-url" title="{escape(url)}" target="_blank" rel="noopener noreferrer">
            {favicon_html}<span class="snapshot-url-text">{snapshot_url_text(url)}</span>
        </a>
        <span class="snapshot-mobile-saved">Saved {escape(date_text)} at {escape(time_text)}</span>
    </td>
    <td class="snapshot-tags-cell">
        {tag_cell}
    </td>
    <td class="snapshot-status-cell">
        {status_html}
    </td>
    <td class="snapshot-files-cell">
        <span data-number-for="{escape(url)}" title="{num_outputs} successful outputs">
            {icons_cell}
        </span>
    </td>
    <td class="snapshot-size-cell">
        <a href="{escape(files_url)}" title="View archived file manifest">
            {size_cell}
        </a>
        <small>{num_outputs} result{output_plural}</small>
    </td>
</tr>
"""
    return mark_safe(html)


@register.simple_tag(takes_context=True)
def snapshot_preview_url(context, snapshot, path: str = "", result=None, name=None, *, snapshot_files: bool = True) -> str:
    snapshot_id = _snapshot_id(snapshot)
    # Shared files keep separate preview addresses, including after reload.
    if name and result and get_plugin_name(name) != get_plugin_name(result.plugin):
        query = "card=" + name
        if get_plugin_template(name, "full", fallback=False):
            query += "&preview=1"
        if context.get("STATIC_EXPORT"):
            target = context["STATIC_PREVIEW_PATHS"].get((name, path), path)
            return _snapshot_url_for_context(context, snapshot, target + "?" + query)
        return _version_card_url(context, result, _snapshot_url_for_context(context, snapshot, path + "?" + query))
    if context.get("STATIC_EXPORT") and (preview := context.get("STATIC_PREVIEW_PATHS", {}).get(path)):
        return _snapshot_url_for_context(context, snapshot, preview)
    plugin = getattr(result, "plugin", "") if result else ""
    # Focus the file browser on the selected output when a thumbnail opens it.
    from archivebox.plugins.cards import has_file_card
    from archivebox.plugins.discovery import get_snapshot_role_names

    folder, _, filename = path.rpartition("/")
    config = context.get("CONFIG")
    if (
        snapshot_files
        and folder in get_snapshot_role_names("files")
        and (not plugin or plugin == folder)
        and filename
        and not context.get("STATIC_EXPORT")
    ):
        view = next(iter(get_file_previewers(path)), "")
        # The installed file browser can host the reader on either origin.
        # Its nested saved document keeps the replay sandbox in both modes.
        url = build_snapshot_files_url(
            str(snapshot_id),
            folder,
            request=context.get("request"),
            config=config,
            browse_mode="preview",
            browse_focus=filename,
            previewer=view,
            # Match the file browser's initial selection so opening a card
            # preserves the plugin anchor in the snapshot URL.
            card=folder if not view and has_file_card(folder, filename) else "",
        )
        return _version_card_url(context, result or snapshot, url)
    url = _build_snapshot_preview_url(
        str(snapshot_id),
        path,
        request=context.get("request"),
        config=context.get("CONFIG"),
        plugin=plugin,
        base_url=_snapshot_base_url_for_context(context, snapshot) if context.get("STATIC_EXPORT") else None,
    )
    # Direct links must select the same preview as the JavaScript main frame;
    # an older generated document may still have immutable browser caching.
    return _version_card_url(context, result or snapshot, url) if url != "about:blank" else url


@register.simple_tag
def plugin_icon_sprite() -> str:
    """Every list-row plugin icon's SVG, drawn once per page (see get_plugin_list_icon)."""
    return get_plugin_icon_sprite()


@register.simple_tag
def plugin_icon(plugin: str, image: bool = False) -> str:
    """
    Render the icon for a plugin.

    Usage: {% plugin_icon "screenshot" %}
    """
    if image:
        # Plugin markup must never participate in the card header layout.
        # A self-contained image also works in exported snapshot pages.
        asset = get_plugin_icon_asset(get_plugin_name(plugin), wrapped=False)
        if not asset:
            return "📁"
        svg = asset[1].replace(b"<svg ", b'<svg style="color-scheme:light dark;color:CanvasText" ', 1)
        return format_html('<img src="data:image/svg+xml;base64,{}" width="16" height="16" alt="">', base64.b64encode(svg).decode())
    icon_html = get_plugin_icon(plugin)
    return mark_safe(
        f'<span class="abx-plugin-icon" style="display:inline-flex; width:20px; height:20px; align-items:center; justify-content:center;">{icon_html}</span>',
    )


def _version_card_url(context, result, url: str) -> str:
    """Keep warm cards reusable, but invalidate their assets after a recapture."""
    if context.get("STATIC_EXPORT"):
        return url
    from archivebox.core.context_processors import get_static_cache_key

    # Viewer code changes independently of the saved output. Reuse the existing
    # deployment key so old immutable HTML cannot hide an upgraded viewer.
    cache_key = context.get("STATIC_CACHE_KEY")
    if not cache_key:
        cache_key = context["STATIC_CACHE_KEY"] = get_static_cache_key()
    # The preview tag also accepts a bare snapshot ID. It still needs the
    # deployment key when no row is available to add a recapture timestamp.
    modified = context.get("card_modified_at") or getattr(result, "modified_at", None)
    revision = f"{int(modified.timestamp())}.{modified.microsecond:06d}-{cache_key}" if modified else cache_key
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "_abx_rev"]
    return urlunsplit(parts._replace(query=urlencode([*query, ("_abx_rev", revision)])))


def _viewer_styles(context, plugin=None):
    from django.template.loader import render_to_string

    stylesheet = render_to_string("core/typography.html", context)
    # Only the installed viewer owns this head. Never inject viewer styles
    # into a replayed web page, raw download or the captured files on disk.
    scheme = ui_color_scheme(context)
    if scheme != "light":
        stylesheet += render_to_string("core/viewer_theme.html", {"scheme": scheme, "plugin": plugin, "request": context.get("request")})
    if plugin == "ytdlp":
        stylesheet += render_to_string("core/ytdlp.html", {"request": context.get("request")})
    return stylesheet


def card_document(fragment, context):
    """Use the same isolated viewport for fragment cards in both transports."""
    if str(fragment).lstrip().lower().startswith("<!doctype html"):
        return str(fragment)

    return (
        '<!doctype html><html><head><meta charset="utf-8"><style>'
        "html,body{margin:0;width:100%;height:100%;overflow:hidden}"
        "body>iframe{display:block;width:100%;height:100%;border:0}"
        f"</style>{CARD_OVERFLOW_STYLE}{_viewer_styles(context)}</head><body>"
        f"{fragment}</body></html>"
    )


@register.simple_tag(takes_context=True)
def plugin_card(context, result, name=None) -> str:
    """
    Render the card template for an archive result.

    Usage: {% plugin_card result %}

    Context variables passed to template:
        - result: ArchiveResult object
        - snapshot: Parent Snapshot object
        - output_path: Path to output relative to snapshot dir (from embed_path())
        - plugin: Plugin base name
    """
    from archivebox.core.models import ArchiveResult

    if result is None or not isinstance(result, ArchiveResult):
        return ""

    plugin = get_plugin_name(name or result.plugin)
    card_url = ""
    key = result.pk if plugin == get_plugin_name(result.plugin) else (result.pk, plugin)
    if path := context.get("STATIC_CARD_PATHS", {}).get(key):
        card_url = _snapshot_url_for_context(context, result.snapshot, path)
    elif not context.get("STATIC_EXPORT"):
        # The cover and expanded stack both embed this one card document. Run
        # plugin code on the snapshot origin so it can read saved files without
        # exposing raw archives or the admin session to the collection page.
        # snapshot_id is on the row already; result.snapshot would load the
        # whole parent Snapshot once per list row just to read its id.
        card_url = build_snapshot_url(
            str(result.snapshot_id),
            f"_card/{result.id}",
            request=context.get("request"),
            config=context.get("CONFIG"),
        )
        params = {}
        if plugin != get_plugin_name(result.plugin):
            params["card"] = plugin
        if context.get("card_is_thumbnail"):
            params["_abx_thumbnail"] = "1"
        if params:
            card_url += "?" + urlencode(params)
    if card_url:
        sandbox = "allow-scripts" if context.get("opaque_plugin_card") else "allow-scripts allow-same-origin"
        card_html = (
            f'<iframe src="{escape(_version_card_url(context, result, card_url))}" title="{escape(display_plugin_name(plugin))} card" '
            f'loading="lazy" fetchpriority="low" sandbox="{sandbox}" '
            'style="width:100% !important;height:100% !important;transform:none !important;border:0"></iframe>'
        )
        return mark_safe(card_html)
    return render_plugin_card_document(context, result)


@register.simple_tag
def snapshot_results(snapshot, plugins: str):
    """Load the named plugins' manifests once for reuse across template loops."""
    names = {name.strip() for name in plugins.split(",") if name.strip()}
    prefetched = snapshot.__dict__.get("_prefetched_objects_cache", {}).get("archiveresult_set")
    if prefetched is not None:
        return [result for result in prefetched if result.plugin in names]
    # The reverse manager needs snapshot_id to attach its known parent without
    # fetching that deferred field separately for every result.
    return snapshot.archiveresult_set.filter(plugin__in=names).only("snapshot_id", "plugin", "output_files")


@register.simple_tag
def manifest_sources(captures, plugins: str, include_mime: bool = True) -> str:
    """Serialize the saved files used by a card's JavaScript source list."""
    from django.utils.html import escapejs

    # Django resolves several template variables and filters per file. Walk
    # the selected manifests once and keep the same escaping and record order.
    names = set(plugins.split(","))
    sources = []
    for capture in captures:
        if capture.plugin not in names or not isinstance(capture.output_files, dict):
            continue
        plugin = escapejs(capture.plugin)
        for path, info in capture.output_files.items():
            if not isinstance(info, dict):
                info = {}
            root = "true" if info.get("root_relative") else "false"
            mime = f"mime:'{escapejs(info.get('mimetype', ''))}'," if include_mime else ""
            size = _coerce_output_file_size(info.get("size")) or 0
            sources.append(f"{{path:'{escapejs(path)}',plugin:'{plugin}',root:{root},{mime}size:{size}}},")
    return mark_safe("".join(sources))


@register.simple_tag
def manifest_file_count(captures, plugin: str, exclude_parts: str = "", exclude_prefixes: str = "", exclude_names: str = "") -> int:
    """Count distinct valid plugin-relative paths from already-loaded manifests."""
    excluded_parts = set(filter(None, exclude_parts.split(",")))
    excluded_prefixes = tuple(filter(None, exclude_prefixes.split(",")))
    excluded_names = set(filter(None, exclude_names.split(",")))
    paths = set()
    for capture in captures:
        if capture.plugin != plugin or not isinstance(capture.output_files, dict):
            continue
        for path, info in capture.output_files.items():
            # Preserve literal manifest path semantics, including root-relative
            # references. Filesystem normalization would hide invalid ./ or //
            # components; rebuilding OutputManifest would copy/sort every row.
            relative = path if isinstance(info, dict) and info.get("root_relative") else f"{plugin}/{path}"
            relative = relative.removeprefix(f"{plugin}/")
            parts = relative.split("/")
            if any(part in {"", ".", ".."} for part in parts):
                continue
            if excluded_parts.intersection(parts) or relative.startswith(excluded_prefixes) or relative in excluded_names:
                continue
            paths.add(relative)
    # Cards need this scalar, not thousands of serialized paths. Exclusions
    # belong to the calling plugin; the full file-browser manifest is untouched.
    return len(paths)


class PassiveCardFrames(HTMLParser):
    """Select the thumbnail representation only for already scriptless frames."""

    def __init__(self, document: str, output_url: str):
        super().__init__()
        self.output_url = output_url
        self.offsets = [0, *(match.end() for match in re.finditer("\n", document))]
        self.edits = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if (
            tag != "iframe"
            or values.get("src") != self.output_url
            or "sandbox" not in values
            or "allow-scripts" in (values["sandbox"] or "").lower().split()
        ):
            return
        url = urlsplit(self.output_url)
        query = [item for item in parse_qsl(url.query, keep_blank_values=True) if item[0] != "preview"]
        thumbnail_url = urlunsplit(url._replace(query=urlencode([*query, ("preview", "thumbnail")])))
        attributes = "".join(
            f' {name}="{escape(thumbnail_url if name == "src" else value)}"' if value is not None else f" {name}" for name, value in attrs
        )
        line, column = self.getpos()
        start = self.offsets[line - 1] + column
        self.edits.append((start, start + len(self.get_starttag_text() or ""), f"<iframe{attributes}>"))


def _viewer_template(source, context):
    """Authorize scripts declared in the installed template before substituting saved values."""
    from archivebox.misc.serve_static import authorize_viewer_scripts

    request = context.get("request")
    config = getattr(request, "archivebox_config", None)
    if context.get("STATIC_EXPORT") or not config or not config.SHOULD_NEUTER_RISKY_REPLAY:
        return source

    # Nonce the template, never the rendered HTML. Otherwise a script tag
    # introduced by a filename or metadata would receive the same authority.
    # Keep the nonce out of the compiled-template cache key.
    authorize_viewer_scripts(request, source)
    return re.sub(r"<script(?=[\s>])", '<script nonce="{{ request.archivebox_viewer_nonce }}"', source, flags=re.I)


def render_plugin_full_document(
    snapshot,
    rel_path,
    result,
    *,
    output_url,
    snapshot_details_url,
    context=None,
    fallback=False,
    plugin=None,
    previewer=None,
):
    """Render a previewer or full card for live and portable pages."""
    plugin = plugin or (get_plugin_name(result.plugin) if result else Path(rel_path).parts[0])
    owner, slot = previewer or (plugin, "full")
    source = get_plugin_template(owner, slot, fallback=fallback)
    # A plugin whose live URL serves the original bytes may still need a
    # previewer on disk. Existing full templates always take precedence.
    if not source and context and context.get("STATIC_EXPORT"):
        source = get_plugin_template(plugin, "static_full", fallback=False)
    if not source:
        return ""
    context = context or {}

    if not previewer and plugin == "ytdlp":
        # The installed player repeats this fallback in its heading and queue
        # script. Clear only template literals, before any saved titles are read.
        source = source.replace("In this archive", "")

    def record_urls():
        # Django resolves context callables only when a template reads them.
        # Most full cards need no admin links; querying every capture result and
        # reversing its URLs otherwise amplifies concurrent preview requests.
        if context.get("STATIC_EXPORT"):
            return {}
        from django.urls import reverse
        from archivebox.core.routes_util import build_admin_url

        results = snapshot.__dict__.get("_admin_archiveresults")
        if results is None:
            results = snapshot.__dict__.get("_prefetched_objects_cache", {}).get("archiveresult_set")
        pairs = (
            [(item.pk, item.process_id) for item in results]
            if results is not None and all("process_id" in item.__dict__ for item in results)
            else snapshot.archiveresult_set.values_list("id", "process_id")
        )
        record_urls = {"ArchiveResult": {}, "Process": {}}
        for result_id, process_id in pairs:
            for model, route, record_id in (
                ("ArchiveResult", "admin:core_archiveresult_change", result_id),
                ("Process", "admin:machine_process_change", process_id),
            ):
                if record_id:
                    record_urls[model][str(record_id)] = build_admin_url(reverse(route, args=[record_id]), request=context.get("request"))
        return record_urls

    def directory_query():
        # Only materialize the file browser for templates that link to it.
        # Opening a folder directly under file:// shows the OS listing.
        if render_directory := context.get("STATIC_DIRECTORY_INDEX"):
            render_directory(plugin)
            return "index.html"
        return "?files=1"

    catalog = get_plugin_catalog()
    display_name = display_plugin_name(plugin)
    # Keep plugin assets first, then resolve shared includes the same way
    # as other ArchiveBox templates in both live and exported previews.
    engine = template.Engine.get_default()
    plugin_dirs = [catalog[owner].path] if owner in catalog else []
    document = (
        template.Engine(
            debug=False,
            dirs=[str(path) for path in (*plugin_dirs, *engine.dirs)],
            libraries=engine.libraries,
        )
        .from_string(_viewer_template(source, context))
        .render(
            template.Context(
                {
                    **context,
                    "reader_title": display_name,
                    "record_urls": record_urls,
                    "directory_query": directory_query,
                    # Older templates request only README files. Keep that
                    # public context key lazy until their packages update.
                    "STATIC_README_PREVIEWS": lambda: {
                        path: read for path, read in context.get("STATIC_FILE_PREVIEWS", {}).items() if Path(path).stem.lower() == "readme"
                    },
                    "result": result,
                    "snapshot": snapshot,
                    "output_path": output_url,
                    "output_path_raw": rel_path,
                    "snapshot_details_url": snapshot_details_url,
                    "plugin": plugin,
                    "display_name": display_name,
                    "plugin_icon": get_plugin_icon(plugin),
                    "preview_base": f"{output_url.rsplit('/', 1)[0]}/",
                },
            ),
        )
    )

    # Shared previewers live under base. Select the theme by the actual
    # previewer so a reader or player gets its styles regardless of extractor.
    stylesheet = _viewer_styles(context, slot.removeprefix("previewers/") if owner == "base" and previewer else owner)
    return add_document_metadata(document.replace("</head>", stylesheet + "</head>", 1), snapshot.url)


def write_static_ui_assets(export_root):
    """Bundle the shared UI stylesheet and fonts with portable HTML."""
    import shutil
    from django.contrib.staticfiles import finders

    stylesheet_path = finders.find("typography.css")
    if not stylesheet_path:
        raise FileNotFoundError("typography.css")
    stylesheet = Path(stylesheet_path)
    fonts = stylesheet.parent / "fonts" / "open-sans"
    target = Path(export_root) / "_archivebox" / "ui"
    # Stable assets are shared by every detail page in this export.
    if (target / "typography.css").is_file() and (target / "fonts/open-sans/font.css").is_file():
        if (target / "typography.css").read_bytes() == stylesheet.read_bytes() and (target / "fonts/open-sans/font.css").read_bytes() == (
            fonts / "font.css"
        ).read_bytes():
            return
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stylesheet, target / "typography.css")
    shutil.copytree(fonts, target / "fonts/open-sans", dirs_exist_ok=True)


def write_static_plugin_previews(context, *, player_files: dict[str, str] | None = None):
    """Materialize existing output previews beside unchanged saved files."""
    import zipfile

    from django.template.loader import render_to_string
    from archivebox.misc.serve_static import (
        _iter_visible_files,
        _safe_zip_stem,
        _render_directory_index,
        _render_text_preview_document,
        _render_image_preview_document,
        _render_markdown_document,
    )
    from archivebox.plugins.discovery import render_plugin_file_preview, render_plugin_full_response

    snapshot = context["snapshot"]
    directory = Path(context["STATIC_EXPORT_DIR"])
    previews = context["STATIC_PREVIEW_PATHS"]
    generated = directory / "_archivebox"
    if generated.is_symlink():
        raise ValueError("Invalid snapshot preview directory")
    generated.mkdir(exist_ok=True)
    in_place = "STATIC_EXPORT_ROOT" not in context

    def open_viewer(name):
        if in_place:
            # Replace previous generated pages without following links or
            # modifying any other snapshot that shares an inode.
            from atomicwrites import atomic_write

            return atomic_write(generated / name, mode="wb", overwrite=True)
        return (generated / name).open("xb")

    def save(path, document, kind):
        from django.templatetags.static import static

        document = add_document_metadata(document, snapshot.url)
        base = re.search(r'<base href="([^"]+)"', document)
        document_base = (generated / unescape(base[1])).resolve() if base else generated
        stylesheet = Path(context.get("STATIC_EXPORT_ROOT", CONSTANTS.DATA_DIR)) / "_archivebox/ui/typography.css"
        font_url = quote(os.path.relpath(stylesheet, document_base), safe=_STATIC_URL_SAFE)
        document = document.replace(static("typography.css"), font_url)
        filename = f"{hashlib.sha256(path.encode()).hexdigest()[:16]}-{kind}.html"
        with open_viewer(filename) as viewer:
            viewer.write(document.encode())
        name = f"_archivebox/{filename}"
        # A previewer can use srcdoc to measure a sandboxed local file. Django
        # calls read_text only for documents the plugin actually embeds.
        if kind == "file":
            context.setdefault("STATIC_FILE_PREVIEWS", {})[path] = (generated / filename).read_text
        if kind == "full" and path in previews:
            # A full card can embed the portable previewer for
            # its primary output. Keep that URL available to its cards, too.
            context.setdefault("STATIC_FILE_PREVIEW_PATHS", {})[path] = previews[path]
        if kind == "card":
            return name
        if kind == "source":
            directory_previews[path] = name
        else:
            previews[path] = name

    directory_previews = {}
    preview_directories = set()
    full_paths = set()
    files = {}
    file_mimes = {}
    rendered_files = set()
    for output in context["archiveresults"]:
        result = output.get("result")
        if result:
            manifest = result.output_file_map()
            for path in manifest:
                if relative := result.output_file_path(path, output_file_map=manifest):
                    files[relative] = directory / relative
                    file_mimes[relative] = str(manifest[path].get("mimetype") or "")
        if path := output.get("path"):
            files[str(path)] = directory / str(path)
    player_files = player_files or {}
    loose_players = {path: directory / path for path in sorted(player_files) if path not in files}
    files.update(loose_players)
    loose_items = {item["path"]: item for item in context["loose_items"]}
    # File origins cannot fetch sibling bytes. Package inputs once for the
    # installed viewers that read them; media and downloads keep their URLs.
    from collections import defaultdict
    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    inputs = defaultdict(list)
    data_extensions = (".json", ".jsonld", ".jsonl", ".ndjson", ".txt", ".md", ".markdown", ".csv", ".tsv", ".xml", ".xmltei")
    data_extensions += (".log", ".http", ".ics", ".vtt", ".srt", ".description", ".mhtml")
    for name in files:
        if name.lower().endswith(data_extensions):
            inputs[name.partition("/")[0]].append(name)

    @lru_cache(maxsize=None)
    def package_file(name):
        filename = hashlib.sha256(name.encode()).hexdigest()[:16] + "-data.js"
        try:
            with resolve_contained_file(directory, name) as (source, _), source.open("rb") as reader, open_viewer(filename) as stream:
                # Multiples of three avoid padding between chunks. Only base64
                # reaches the script, never executable text from a capture.
                stream.write(b'document.currentScript.dataset.bytes="')
                while block := reader.read(3 * 65536):
                    stream.write(base64.b64encode(block))
                stream.write(b'";')
        except (FileNotFoundError, ValueError):
            return None
        return filename

    def portable_document(document, plugin, path):
        if not re.search(r"\bfetch\s*\(", document):
            return document
        # Viewers may narrow their inputs or require data from other captures.
        # Leave that knowledge with their installed presentation modules.
        select = getattr(plugin_module(plugin, "cards"), "static_preview_files", None)
        paths = inputs[path.partition("/")[0]]
        if path.lower().endswith((".html", ".htm")):
            paths = [*paths, path]
        if select:
            paths = select(paths=paths, files=files.keys())
        scripts = {name: filename for name in paths if (filename := package_file(name))}
        loader = render_to_string("static/preview_files.html", {"files": scripts})
        return document.replace("</head>", loader + "</head>", 1)

    # File players and folder indexes write into the exported copy only.
    for path, source in () if in_place else files.items():
        if path in previews or not source.resolve().is_relative_to(directory.resolve()) or not source.is_file():
            continue
        output_url = "../" + quote(path, safe=_STATIC_URL_SAFE)
        mime = mimetypes.guess_type(source.name)[0] or ""
        document = ""
        kind = "file"
        provider = None
        previewer = get_file_previewer(path, file_mimes.get(path) or mime, root=directory)
        if previewer and previewer[1]:
            document = render_plugin_full_document(
                snapshot,
                path,
                None,
                previewer=previewer,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            document = portable_document(document, previewer[0], path)
        elif previewer:
            provider = previewer[0]
            from archivebox.config.common import get_config
            from archivebox.plugins.discovery import get_static_asset_bundle, read_static_assets

            asset_root = Path(context["STATIC_EXPORT_ROOT"]) / "_archivebox" / "viewers" / provider
            if not asset_root.exists() and "file-preview" in get_plugin_catalog()[provider].manifest.get("static_assets", {}):
                _, paths = get_static_asset_bundle("file-preview", provider=provider)
                for asset_path, data in read_static_assets(context.get("CONFIG") or get_config(), provider, paths).items():
                    target = asset_root / asset_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            static_base = quote(os.path.relpath(asset_root / "_static", generated), safe=_STATIC_URL_SAFE) + "/"
            document = render_plugin_file_preview(provider, source.name, output_url, static_base=static_base)
        elif asset_provider := player_files.get(path):
            response = render_plugin_full_response(
                source.name,
                output_url,
                provider=asset_provider,
                fallback_url=snapshot.url,
                static_base=f"viewers/{quote(asset_provider, safe='')}/_static/",
            )
            if response is not None:
                document = response[0]
                kind = "full"
                full_paths.add(path)
        elif source.suffix.lower() == ".zip":
            document = render_to_string(
                "static/directory_index.html",
                {"title": source.name, "output_path": output_url, "archive_size": source.stat().st_size},
            )
        elif source.suffix.lower() in {".md", ".markdown"}:
            if source.stat().st_size <= 10 * 1024 * 1024:
                document = _render_markdown_document(source.read_text(errors="replace"))
                base = "../" + quote(str(Path(path).parent), safe=_STATIC_URL_SAFE) + "/"
                document = document.replace("<head>", f'<head><base href="{escape(base)}">', 1)
        elif source.suffix.lower() in _TEXT_PREVIEW_EXTS or (mime.startswith("text/") and mime not in {"text/html", "text/css"}):
            if source.stat().st_size <= 10 * 1024 * 1024:
                document = _render_text_preview_document(source.read_text(errors="replace"), source.name)
        elif source.suffix.lower() in _IMAGE_PREVIEW_EXTS:
            document = _render_image_preview_document(output_url, source.name)
        if document:
            save(path, document, kind)
            if path in loose_players or path in loose_items:
                item = loose_items.setdefault(path, {"path": path, "name": path, "size": source.stat().st_size})
                item["preview_path"] = previews[path]
            if previewer:
                rendered_files.add(path)
            if previewer or path in player_files:
                parent = source.parent
                while parent != directory:
                    preview_directories.add(parent)
                    parent = parent.parent

    context["loose_items"] = list(loose_items.values())

    # Materialize the same native browser, preserving any original index page.
    def render_directory(relative):
        folder = directory / relative
        if folder == directory or not folder.resolve().is_relative_to(directory.resolve()) or not folder.is_dir():
            return
        index = folder / "index.html"
        if not index.exists():
            # file:// cannot fetch sibling source bytes. Give folder links a
            # portable viewer while keeping the rendered README/card targets.
            for source in folder.iterdir():
                if (
                    source.suffix.lower() not in {".md", ".markdown", ".html", ".htm"}
                    or not source.is_file()
                    or source.stat().st_size > 10 * 1024 * 1024
                ):
                    continue
                path = source.relative_to(directory).as_posix()
                if path in rendered_files:
                    continue
                output_url = "../" + quote(path, safe=_STATIC_URL_SAFE)
                save(
                    path,
                    _render_text_preview_document(source.read_text(errors="replace"), source.name, download_url=output_url),
                    "source",
                )
            # A browser opened on disk cannot fetch siblings to assemble a
            # ZIP. Package the originals before generating child index pages.
            # Only portable copies materialize directory browsers.
            # Chrome ignores the download filename across opaque file: origins.
            # Keep the generated key in the parent and the folder name on disk.
            key = hashlib.sha256(folder.relative_to(directory).as_posix().encode()).hexdigest()[:16]
            stem = _safe_zip_stem(folder.name)[:240]
            bundle = generated / key / f"{stem}.zip"
            bundle.parent.mkdir()
            root = folder.resolve()
            with zipfile.ZipFile(bundle, "x", zipfile.ZIP_DEFLATED) as archive:
                for entry in _iter_visible_files(root):
                    archive.write(entry, Path(stem) / entry.relative_to(root))
            response = _render_directory_index(
                None,
                folder.relative_to(directory).as_posix(),
                folder,
                directory,
                static_previews=previews | directory_previews,
                zip_url=quote(os.path.relpath(bundle, folder), safe="/"),
                static_export_root=context.get("STATIC_EXPORT_ROOT", CONSTANTS.DATA_DIR),
            )
            index.write_bytes(response.content)
            # file:// has no index resolution. Follow the folders the browser
            # actually lists, without walking unrelated captures or symlinks.
            if not in_place:
                for child in folder.iterdir():
                    if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                        continue
                    render_directory(child.relative_to(directory))
        return index.relative_to(directory).as_posix()

    for folder in sorted(preview_directories):
        render_directory(folder.relative_to(directory))
    if not in_place:
        context["STATIC_DIRECTORY_INDEX"] = render_directory

    for output in context["archiveresults"]:
        path = str(output.get("path") or "")
        result = output.get("result")
        name = get_plugin_name(output["name"])
        if result and name != get_plugin_name(result.plugin):
            # Two plugins can share the input file, never the generated page.
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                plugin=name,
                output_url="../" + quote(path, safe=_STATIC_URL_SAFE),
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            if document:
                previews[name, path] = save(f"{name}/{path}", portable_document(document, name, path), "card")
                output["static_full_preview"] = True
            continue
        if path in full_paths:
            output["static_full_preview"] = True
            continue
        if path in rendered_files:
            continue
        source = directory / path
        if not path or not source.resolve().is_relative_to(directory.resolve()) or not source.exists():
            continue
        result = output.get("result")
        output_url = "../" + quote(path, safe=_STATIC_URL_SAFE)
        plugin = get_plugin_name(result.plugin) if result else Path(path).parts[0]
        document = ""
        if in_place and (previewer := get_file_previewer(path, file_mimes.get(path, ""), root=directory)) and previewer[1]:
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                previewer=previewer,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            if document:
                save(path, portable_document(document, previewer[0], path), "file")
            continue
        if plugin_has_custom_full_response(plugin) and source.is_file():
            if in_place:
                continue
            # The live index transport requires a same-path ?preview=1 URL.
            # Portable viewers let the player read the unchanged WACZ directly.
            response = render_plugin_full_response(source.name, output_url, fallback_url=snapshot.url, static_base="../_static/")
            if response is not None:
                document = response[0]
        else:
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
        if document:
            if not plugin_has_custom_full_response(plugin):
                document = portable_document(document, plugin, path)
                document = document.replace("</head>", CARD_TITLEBAR_SCRIPT + "</head>", 1)
            save(path, document, "full")
            full_paths.add(path)
            output["static_full_preview"] = True

    # Like /_card/, use a separate document per result. Relative URLs and
    # location.href then work in card scripts, and large grids stay lazy.
    cards = context["STATIC_CARD_PATHS"] = {}
    for output in context["archiveresults"]:
        result = output.get("result")
        plugin = get_plugin_name(output["name"])
        if not result or not get_plugin_template(plugin, "card", fallback=False):
            continue
        key = result.pk if plugin == get_plugin_name(result.plugin) else (result.pk, plugin)
        if key in cards:
            continue
        # Discovery can choose a different existing output from the result's
        # original embed path, especially for partial or older collections.
        card_context = {**context, "STATIC_EXPORT_DIR": generated, "output_path_raw": output["path"]}
        fragment = render_plugin_card_document(template.Context(card_context), result, plugin=plugin)
        document = card_document(fragment, card_context)
        cards[key] = save(str(key), portable_document(document, plugin, output["path"]), "card")


def render_plugin_card_document(context, result, *, plugin=None) -> str:
    """Render one plugin card template for the trusted snapshot-origin frame."""
    plugin = plugin or get_plugin_name(result.plugin)
    has_card_template = bool(get_plugin_template(plugin, "card", fallback=False))
    template_str = _viewer_template(get_plugin_template(plugin, "card"), context)

    raw_output_path = context.get("output_path_raw") or result.embed_path() or ""
    output_url = _version_card_url(context, result, _snapshot_url_for_context(context, result.snapshot, raw_output_path or ""))

    icon_html = get_plugin_icon(plugin)
    media_files = _list_media_files(result, include_filesystem_fallback=bool(context.get("STATIC_EXPORT")))
    media_file_count = len(media_files)
    if context.get("STATIC_EXPORT") and media_files:
        media_files = [
            item
            for item in media_files
            if (media_path := Path(str(item.get("path") or "")))
            and not media_path.is_absolute()
            and ".." not in media_path.parts
            and (Path(context.get("output_dir") or result.snapshot_dir) / media_path).is_file()
        ]
        media_file_count = len(media_files)
    if media_files:
        for item in media_files:
            path = item.get("path") or ""
            item["url"] = _version_card_url(context, result, _snapshot_url_for_context(context, result.snapshot, path)) if path else ""

    output_lower = (raw_output_path or "").lower()
    force_text_preview = output_lower.endswith(_TEXT_PREVIEW_EXTS)

    # A single fragment rendered without an exported viewer still needs
    # a text fallback. Whole exports have the same installed cards as live.
    if context.get("STATIC_EXPORT") and "STATIC_CARD_PATHS" not in context and force_text_preview:
        template_str = None

    # Create a mini template and render it with context
    try:
        if (
            template_str
            and raw_output_path
            and str(raw_output_path).strip() not in (".", "/", "./")
            and (has_card_template or not force_text_preview)
        ):
            # Many viewers request the same plugin at once. Cache only the
            # parsed template, keeping the authorized result and URLs local.
            tpl = _compiled_plugin_template(template.Engine.get_default(), template_str)
            ctx = template.Context(
                {
                    **context.flatten(),
                    "result": result,
                    "snapshot": result.snapshot,
                    "output_path": output_url,
                    "output_path_raw": raw_output_path,
                    "plugin": plugin,
                    "display_name": display_plugin_name(plugin),
                    "plugin_icon": icon_html,
                    "media_file_count": media_file_count,
                    "media_files": media_files,
                },
            )
            rendered = tpl.render(ctx)
            if not context.get("STATIC_EXPORT") and output_lower.endswith((".html", ".htm")):
                # A sandbox stops execution, but Chrome's preload scanner can
                # still fetch script tags. Full replay keeps its original URL.
                frames = PassiveCardFrames(rendered, output_url)
                frames.feed(rendered)
                for start, end, replacement in reversed(frames.edits):
                    rendered = rendered[:start] + replacement + rendered[end:]
            # Only return non-empty content (strip whitespace to check)
            if rendered.strip():
                if rendered.lstrip().lower().startswith("<!doctype html"):
                    stylesheet = _viewer_styles(context.flatten())
                    rendered = rendered.replace("</head>", CARD_OVERFLOW_STYLE + stylesheet + "</head>", 1)
                    rendered = add_document_metadata(rendered, result.snapshot.url)
                if context.get("STATIC_EXPORT") and context.get("STATIC_CARD_PATHS") is not None:
                    # Miniature full cards in card templates normally use
                    # the server's ?preview=1 route. Keep their actual iframe
                    # and styling, pointing at the materialized viewer.
                    preview = context["STATIC_PREVIEW_PATHS"].get(raw_output_path)
                    if preview:
                        url = _snapshot_url_for_context(context, result.snapshot, preview)
                        rendered = rendered.replace(f'src="{escape(output_url)}?preview=1', f'src="{escape(url)}?preview=1')
                    return mark_safe(rendered)
                if context.get("STATIC_EXPORT") and rendered.lstrip().lower().startswith("<!doctype html"):
                    # Static exports have no _card route. Keep the same card
                    # document in both stack positions, with relative saved-file
                    # URLs resolved against the exported index page.
                    return mark_safe(
                        f'<iframe srcdoc="{escape(rendered)}" title="{escape(display_plugin_name(plugin))} card" '
                        'loading="lazy" sandbox="allow-scripts allow-same-origin" '
                        'style="width:100% !important;height:100% !important;max-width:100% !important;'
                        'transform:none !important;border:0"></iframe>',
                    )
                return mark_safe(rendered)
    except (template.TemplateSyntaxError, AttributeError, TypeError, ValueError):
        rendered = ""

    if force_text_preview and not context.get("STATIC_EXPORT"):
        # Read archived text only when the browser requests its preview, never
        # while rendering the outer snapshot HTML (payloads may live on B2).
        preview_url = _build_snapshot_preview_url(
            str(_snapshot_id(result.snapshot)),
            raw_output_path,
            request=context.get("request"),
            config=context.get("CONFIG"),
            plugin=plugin,
        )
        return mark_safe(
            f'<iframe src="{escape(_version_card_url(context, result, preview_url))}" title="{escape(plugin)} preview" '
            'loading="lazy" fetchpriority="low" sandbox="allow-scripts allow-same-origin" '
            'style="border:0;pointer-events:none"></iframe>',
        )

    if force_text_preview and context.get("STATIC_EXPORT"):
        preview = _render_text_file_preview(context.get("output_dir") or result.snapshot_dir, raw_output_path, plugin, icon_html)
        if preview:
            return mark_safe(preview)

    if output_lower.endswith(_TEXT_PREVIEW_EXTS):
        fallback_label = "text"
    else:
        fallback_label = "output"

    return mark_safe(_render_fallback_card(plugin, icon_html, fallback_label))


@register.simple_tag(takes_context=True)
def output_card(context, snapshot, output_path: str, plugin: str) -> str:
    plugin_name = get_plugin_name(plugin)
    icon_html = get_plugin_icon(plugin_name)
    preview = _render_text_file_preview(context.get("STATIC_EXPORT_DIR") or snapshot.output_dir, output_path, plugin_name, icon_html)
    if preview:
        return mark_safe(preview)

    output_lower = (output_path or "").lower()
    fallback_label = "text" if output_lower.endswith(_TEXT_PREVIEW_EXTS) else "output"
    return mark_safe(_render_fallback_card(plugin_name, icon_html, fallback_label))


@register.simple_tag(takes_context=True)
def plugin_full(context, result) -> str:
    """
    Render the full template for an archive result.

    Usage: {% plugin_full result %}
    """
    from archivebox.core.models import ArchiveResult

    if result is None or not isinstance(result, ArchiveResult):
        return ""

    plugin = get_plugin_name(result.plugin)
    template_str = get_plugin_template(plugin, "full")

    if not template_str:
        return ""

    raw_output_path = ""
    raw_output_path = result.embed_path_db() or ""
    if not raw_output_path:
        raw_output_path = result.embed_path() or ""
    if _is_root_snapshot_output_path(raw_output_path):
        return ""
    output_url = _snapshot_url_for_context(context, result.snapshot, raw_output_path)

    try:
        rendered = render_plugin_full_document(
            result.snapshot,
            raw_output_path,
            result,
            output_url=output_url,
            snapshot_details_url=snapshot_detail_url(context, result.snapshot),
            context=context.flatten(),
            fallback=True,
        )
        # Only return non-empty content (strip whitespace to check)
        if rendered.strip():
            return mark_safe(rendered)
        return ""
    except (template.TemplateSyntaxError, AttributeError, TypeError, ValueError):
        return ""


@register.filter
def plugin_name(value: str) -> str:
    """
    Get the base name of a plugin (strips numeric prefix).

    Usage: {{ result.plugin|plugin_name }}
    """
    return get_plugin_name(value)


@register.simple_tag(takes_context=True)
def api_token(context) -> str:
    """
    Return an API token string for the logged-in user, creating one if needed.
    """
    from archivebox.api.auth import get_or_create_api_token

    request = context.get("request")
    user = request.user
    # Even rendering the admin can otherwise insert a new API token.
    if not user or not user.is_authenticated or getattr(request, "migration_warning", ""):
        return ""

    cached = getattr(request, "_template_api_token", None)
    if cached is None or cached[0] != user.pk:
        token = get_or_create_api_token(user)
        cached = (user.pk, token.token if token else "")
        request._template_api_token = cached
    return cached[1]


@register.simple_tag(takes_context=True)
def plugin_settings_grid(context, form):
    from archivebox.core.settings_stream import render_settings_grid

    return render_settings_grid(context, form)


@lru_cache(maxsize=1024)
def _config_field_template(engine, key):
    from django.template.backends.django import Template

    # Most keys have no override. Resolve that fallback once, rather than
    # constructing/copying TemplateDoesNotExist exceptions for every field on
    # every settings page. The engine key isolates template configurations.
    return Template(engine.engine.select_template([f"config/fields/{key}.html", "plugins/config_field.html"]), engine)


@lru_cache(maxsize=2048)
def _render_stock_config_field(field_template, values_json, language):
    # Only the bundled generic field and its explicit scalar inputs qualify.
    # Never cache a request, persona, form or context. Language belongs in the
    # key because Django localizes numeric attributes during rendering.
    return field_template.render(json.loads(values_json))


@register.simple_tag(takes_context=True)
def plugin_config_field(context, plugin, field):
    """A conventional field template overrides the shared schema renderer."""
    from django.conf import settings
    from django.template.loader import render_to_string

    source = None if plugin.get("is_core") else get_plugin_template(plugin["name"], f"config/{field['key']}", fallback=False)
    if source is not None:
        return _compiled_plugin_template(template.engines["django"], source).render({**context.flatten(), "plugin": plugin, "field": field})
    # User-supplied templates may read surrounding help or metadata while their
    # scripts load. Only defer the stock field's descriptive markup.
    defer_details = not (plugin.get("selected") or plugin.get("is_core") or settings.CUSTOM_TEMPLATES_ENABLED)
    if not settings.DEBUG and not settings.CUSTOM_TEMPLATES_ENABLED and len(settings.TEMPLATES) == 1:
        from django.utils.translation import get_language

        field_template = _config_field_template(template.engines["django"], field["key"])
        if Path(field_template.origin.name) == CONSTANTS.PACKAGE_DIR / "templates/plugins/config_field.html":
            values = {"field": field, "defer_field_details": defer_details, "slider_max": context.get("slider_max")}
            serialized = json.dumps(values, ensure_ascii=False)
            # Arbitrarily large user configuration must not occupy an LRU slot.
            # Field values are already masked by the form for sensitive keys.
            if len(serialized) <= 16384:
                return _render_stock_config_field(field_template, serialized, get_language())
            return field_template.render(values)
        return field_template.render({**context.flatten(), "plugin": plugin, "field": field, "defer_field_details": defer_details})
    values = {**context.flatten(), "plugin": plugin, "field": field, "defer_field_details": defer_details}
    return render_to_string([f"config/fields/{field['key']}.html", "plugins/config_field.html"], values)


@register.inclusion_tag("admin/change_list_results.html", takes_context=True)
def snapshot_result_list(context, cl):
    from copy import copy

    from django.contrib.admin.templatetags.admin_list import ResultList, result_list, results
    from django.contrib.admin.utils import display_for_value
    from django.template.loader import get_template

    from archivebox.core.settings_stream import FIRST_SNAPSHOT_ROWS
    from archivebox.core.snapshot_list_cache import save_snapshot_list

    def remember(rows):
        # Only native cells, never the surrounding form, messages, selection
        # counts or CSRF token. Bound the work even for oversized tag lists.
        if cl.snapshot_page_key and sum(len(cell) for row in rows for cell in row) <= 1024 * 1024:
            save_snapshot_list(cl.snapshot_page_key, (cl.snapshot_page_ids, rows, cl.preserved_filters))

    # The stock table consists entirely of HTML-producing admin methods.
    # Django's generic lookup_field otherwise probes model metadata and raises
    # FieldDoesNotExist for every cell. Bind the methods once for both chunks.
    admin = cl.model_admin
    names = tuple(cl.list_display)
    if cl.formset or cl.is_popup or names not in (tuple(admin.list_display), ("action_checkbox", *admin.list_display)):
        return result_list(cl)
    columns = []
    for name in names:
        method = getattr(admin, name)
        empty_value = getattr(method, "empty_value_display", admin.get_empty_value_display())
        css = "action-checkbox" if name == "action_checkbox" else f"field-{name}"
        columns.append((method, empty_value, css, name in cl.list_display_links))

    def render_rows(objects):
        rows = []
        for obj in objects:
            row = ResultList(None)
            for method, empty_value, css, link in columns:
                value = display_for_value(method(obj), empty_value)
                if link:
                    # These links always target the change form. Django has
                    # already encoded the return filters for that destination.
                    url = cl.url_for_result(obj)
                    if cl.preserved_filters:
                        url += "?" + cl.preserved_filters
                    row.append(format_html('<th class="{}"><a href="{}">{}</a></th>', css, url, value))
                else:
                    row.append(format_html('<td class="{}">{}</td>', css, value))
            rows.append(row)
        return rows

    # Keep Django's sort links and headers on every request.
    empty = copy(cl)
    empty.result_list = []
    data = {**result_list(empty), "cl": cl}
    cached_rows = cl.snapshot_cached_rows
    if cached_rows is not None:
        # The date cell carries the return URL, including sidebar mode and
        # sorting. Regenerate that one column when reusing a page across modes.
        if cl.snapshot_cached_filters != cl.preserved_filters:
            links = copy(cl)
            links.list_display = cl.list_display_links
            column = cl.list_display.index("created_at_display")
            for row, link in zip(cached_rows, results(links), strict=True):
                row[column] = link[0]

    def buffered():
        rows = cached_rows
        if rows is None:
            rows = render_rows(cl.result_list)
            remember(rows)
        return {**data, "results": rows}

    if not context.get("defer_snapshot_rows"):
        return buffered()

    # Keep the complete ChangeList for bulk actions, pagination and exports.
    # The template indexes into each slice to attach the correct snapshot ID.
    first, rest = copy(cl), copy(cl)
    first.result_list, rest.result_list = cl.result_list[:FIRST_SNAPSHOT_ROWS], cl.result_list[FIRST_SNAPSHOT_ROWS:]
    head_statuses = {obj.status for obj in first.result_list}
    if any(obj.status == "started" or obj.status not in head_statuses for obj in rest.result_list):
        # A progress bar or status first appearing below the fold can widen the table.
        return buffered()

    label_sets = []
    for obj in cl.result_list:
        tags = cl.model_admin._get_prefetched_tags(obj)
        if tags is None:
            return buffered()
        label_sets.append(frozenset(tag.name for tag in tags))

    # A subset cannot exceed the width of the same widget with more pills.
    # Measure only maximal sets not already present above the fold.
    tail = dict(zip(label_sets[FIRST_SNAPSHOT_ROWS:], rest.result_list, strict=True))
    probes = [
        cl.model_admin.tags_inline(obj)
        for labels, obj in tail.items()
        if not any(labels <= first_labels for first_labels in label_sets[:FIRST_SNAPSHOT_ROWS])
        and not any(labels < other for other in tail)
    ]
    row_template = get_template("admin/change_list_results.html#snapshot_rows")

    # A hit still streams the first visible rows before the rest of the table.
    # Never extend the freshness window simply because a page was revisited.
    head = cached_rows[:FIRST_SNAPSHOT_ROWS] if cached_rows is not None else render_rows(first.result_list)

    def remaining_rows():
        tail_rows = cached_rows[FIRST_SNAPSHOT_ROWS:] if cached_rows is not None else render_rows(rest.result_list)
        rendered = row_template.render({"cl": rest, "results": tail_rows})
        if cached_rows is None:
            remember(head + tail_rows)
        return rendered

    return {
        **data,
        "results": head,
        "snapshot_tag_probes": probes,
        "snapshot_tag_column": cl.list_display.index("tags_inline"),
        "snapshot_row_boundary": context["defer_snapshot_rows"](remaining_rows),
    }


@register.simple_tag
def tag_merge_input(widget_id, placeholder):
    from archivebox.core.widgets import TagEditorWidget

    return TagEditorWidget(
        attrs={"id": widget_id, "placeholder": placeholder, "aria-label": placeholder.rstrip("…")},
        single_name=True,
    ).render("merge_tag_name", None)
