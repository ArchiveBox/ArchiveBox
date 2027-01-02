from urllib.parse import urlsplit, urlunsplit

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

register = template.Library()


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
            template = context.template.engine.get_template("exports/snapshot_export_links.html#export_label")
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


def snapshot_export_menu(request, filters):
    """Keep Share scoped to the saved record, independent of the open Library search."""
    from django.template.loader import render_to_string

    from archivebox.exports.urls import build_snapshot_export_urls

    return render_to_string(
        "exports/snapshot_export_links.html",
        {"export_urls": build_snapshot_export_urls(filters, request=request), "export_menu": True, "export_id": "share"},
        request=request,
    )
