import json
from django import template
from archivebox.search.language import ALIASES, OPERATORS, PUBLIC_ADVANCED_FIELDS, plugin_operators
from archivebox.core.smart_folders import OPERATORS as RULE_OPERATORS, RuleQuery
from archivebox.search.fields import snapshot_plugin_choices
from archivebox.core.permissions import is_admin_user

register = template.Library()


@register.inclusion_tag("search/field.html", takes_context=True)
def search_field(context, value="", name="q", field_id="searchbar", placeholder="", plugin_search=False):
    # Django's admin search_form inclusion tag drops context processor values
    # but keeps the request on RequestContext. Use it to scope plugin operators.
    request = context.get("request") or getattr(context, "request", None)
    operator_definitions = OPERATORS
    if plugin_search and request and is_admin_user(request) and (plugins := plugin_operators()):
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
    # A global admin search can complete registered plugins locally, including
    # installed plugins that have yet to produce their first successful output.
    if request and is_admin_user(request) and not any(key not in {"q", "p", "page", "search_mode", "o", "sidebar"} for key in request.GET):
        next(op for op in operators if op["key"] == "plugins")["choices"] = snapshot_plugin_choices()
    # Public search restricts advanced fields.
    examples = ["tags__name__istartswith:retried", "created_at__past_days:7", "output_size__gte:50MB"]
    admin = request and is_admin_user(request) and (plugin_search or context.get("admin_target") or name == "folder_query")
    if admin:
        examples.insert(0, "failed_plugins__gt:5")
    # Send each distinct lookup list once, even for deeply related fields.
    fields = {}
    for spec in RuleQuery.schema():
        if admin or spec["name"] in PUBLIC_ADVANCED_FIELDS:
            fields.setdefault(tuple(spec["operators"]), []).append(spec["name"])
    return {
        "placeholder": placeholder or "Search snapshots…",
        "value": value or "",
        "name": name,
        "field_id": field_id,
        "operators": json.dumps(operators),
        "lookups": json.dumps([(names, {op: RULE_OPERATORS[op] for op in ops}) for ops, names in fields.items()]),
        "examples": json.dumps(examples),
        "assets_in_head": context.get("search_field_assets_in_head"),
    }
