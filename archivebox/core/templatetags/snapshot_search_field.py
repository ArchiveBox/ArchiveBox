from django import template
from django.urls import reverse
from django_abx_search.templatetags.search_field import search_field as render_search_field
from archivebox.search.language import ALIASES, LIST_FIELDS, OPERATORS, plugin_operators
from archivebox.search.advanced import search_lookups
from archivebox.search.fields import snapshot_plugin_choices
from archivebox.core.permissions import can_view_snapshots, is_admin_user, is_superuser

register = template.Library()


@register.inclusion_tag("search/field.html", takes_context=True)
def search_field(context, value="", name="q", field_id="searchbar", placeholder="", plugin_search=False):
    # Django's admin search_form inclusion tag drops context processor values
    # but keeps the request on RequestContext. Use it to scope plugin operators.
    request = context.get("request") or getattr(context, "request", None)
    admin = bool(
        request
        and is_admin_user(request)
        and (name in {"folder_query", "rule_query"} or ((plugin_search or context.get("admin_target")) and can_view_snapshots(request))),
    )
    operator_definitions = OPERATORS
    if plugin_search and admin and (plugins := plugin_operators()):
        from archivebox.config.common import get_request_config

        config = get_request_config(request, resolve_plugins=True)
        operator_definitions = OPERATORS | {
            key: (icon, description) for key, (plugin, icon, description) in plugins.items() if config.get(plugin.enabled_key, True)
        }
    operators = [
        {
            "key": key,
            "icon": icon,
            "description": description,
            "aliases": [alias for alias, field in ALIASES.items() if field == key and alias != "tag"],
        }
        for key, (icon, description) in operator_definitions.items()
    ]
    # Only unrestricted administrators can complete the entire catalog
    # locally. Other viewers need live choices from their visible outputs.
    catalog = False
    if admin and request is not None:
        catalog = is_superuser(request)
        if catalog and not any(key not in {"q", "p", "page", "search_mode", "o", "sidebar"} for key in request.GET):
            next(op for op in operators if op["key"] == "plugins")["choices"] = snapshot_plugin_choices()
    # Public search restricts advanced fields.
    examples = [
        "tags__name__istartswith:retried",
        "created_at__past_days:7",
        "output_size__gte:50MB",
        'title:"space station"',
        "domain:nasa.gov,esa.int",
        "url:/press-release/",
        "tags:astronomy,infrared",
        "filetype:pdf,png",
        "bookmarked:2026-03",
        "domain:^docs.",
        "tags:^python$,^django$",
    ]
    if admin:
        examples.insert(0, "failed_plugins__gt:5")
    return render_search_field(
        context,
        value,
        name,
        field_id,
        placeholder or "Search snapshots…",
        operators=operators,
        suggestions=reverse("search-suggestions"),
        list_fields=LIST_FIELDS,
        literal_fields=("meta",),
        free_suggestions=("title", "url", "linksto", "linkedfrom", "after", "before", "bookmarked"),
        examples=examples,
        label="Search snapshots",
        lookups=search_lookups(admin, catalog=catalog),
    )
