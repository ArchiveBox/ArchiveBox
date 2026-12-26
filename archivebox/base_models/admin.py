"""Base admin classes for models using UUIDv7."""

__package__ = "archivebox.base_models"

import json
import uuid
from collections.abc import Mapping
from functools import lru_cache
from typing import ClassVar, NotRequired, TypedDict, cast

from django import forms
from django.contrib import admin
from django.db import connections, DatabaseError, models, router
from django.forms.renderers import BaseRenderer
from django.http import HttpRequest, QueryDict
from django.urls import path, register_converter, reverse
from django.utils.html import json_script
from django.utils.safestring import SafeString, mark_safe
from django_object_actions import DjangoObjectActions

from archivebox.core.admin_timing import timed_admin_view


class HexUUIDConverter:
    """URL path converter that canonicalizes UUIDs to their 32-char hex form.

    Accepts both the hyphenated (``aaaaaaaa-bbbb-...``) and bare-hex
    (``aaaaaaaabbbb...``) UUID strings on the way in (Django's UUIDField
    parses either), but ``to_url`` always emits the bare-hex form. This is
    what makes ``reverse("admin:app_model_change", args=[obj.pk])`` produce
    ``/admin/app/model/06a1a8facb0d.../change/`` instead of the default
    hyphenated rendering — admin links throughout the app reverse through
    this converter once ``BaseModelAdmin.get_urls`` swaps in
    ``<hexuuid:object_id>`` below.
    """

    regex = r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

    def to_python(self, value: str) -> str:
        # Strip hyphens but stay as a string — Django admin treats the
        # captured object_id as a string and calls ``model._meta.pk.to_python``
        # itself, so we don't want to short-circuit that.
        return value.replace("-", "")

    def to_url(self, value) -> str:
        if isinstance(value, uuid.UUID):
            return value.hex
        return str(value).replace("-", "")


register_converter(HexUUIDConverter, "hexuuid")


class ConfigOption(TypedDict):
    plugin: str
    type: str | list[str]
    default: object
    description: str
    enum: NotRequired[list[object]]
    pattern: NotRequired[str]
    minimum: NotRequired[int | float]
    maximum: NotRequired[int | float]


class KeyValueWidget(forms.Widget):
    """
    A widget that renders JSON dict as editable key-value input fields
    with + and - buttons to add/remove rows.
    Includes autocomplete for available config keys from the plugin system.
    """

    template_name = ""  # We render manually

    class Media:
        css: ClassVar[dict[str, list[str]]] = {
            "all": [],
        }
        js = [forms.Script("key-value-editor.js", defer=True)]

    def __init__(self, attrs=None, *, excluded_keys: frozenset[str] = frozenset()):
        super().__init__(attrs)
        from archivebox.config.common import UI_MANAGED_CONFIG_KEYS

        self.excluded_keys = excluded_keys | UI_MANAGED_CONFIG_KEYS

    @staticmethod
    @lru_cache(maxsize=32)
    def _render_config_options(excluded_keys: frozenset[str]) -> tuple[str, SafeString]:
        """Render installed schema metadata once per set of visible keys."""
        # Plugin schemas already live for the worker's lifetime. Rebuilding and
        # JSON-escaping their large autocomplete map on every Add/admin form
        # wastes CPU under concurrent requests. Values, IDs and saved secrets
        # remain in render(); only public schema metadata is shared here.
        try:
            from archivebox.config.common import config_field_metadata

            options: dict[str, ConfigOption] = {}
            for key, metadata in config_field_metadata().items():
                if key in excluded_keys:
                    continue
                option_type = metadata.get("type", "string")
                option: ConfigOption = {
                    "plugin": str(metadata.get("plugin", "archivebox")),
                    "type": cast(str | list[str], option_type if isinstance(option_type, (str, list)) else str(option_type)),
                    "default": metadata.get("default", ""),
                    "description": str(metadata.get("description", "")),
                }
                schema = metadata.get("schema")
                if isinstance(schema, Mapping):
                    for schema_key in ("enum", "pattern", "minimum", "maximum"):
                        if schema_key in schema:
                            option[schema_key] = schema[schema_key]
                options[key] = option
        except (ImportError, KeyError, TypeError, ValueError):
            options = {}
        datalist = "\n".join(
            f'<option value="{KeyValueWidget._escape(key)}">{KeyValueWidget._escape(opt["description"][:60] or opt["type"])}</option>'
            for key, opt in sorted(options.items())
        )
        return datalist, json_script(options)

    def _parse_value(self, value: object) -> dict[str, object]:
        # Parse JSON value to dict
        if value is None:
            return {}
        if isinstance(value, str):
            try:
                parsed = json.loads(value) if value else {}
            except json.JSONDecodeError:
                return {}
            return parsed if isinstance(parsed, dict) else {}
        if isinstance(value, Mapping):
            return {str(key): item for key, item in value.items()}
        return {}

    def render(
        self,
        name: str,
        value: object,
        attrs: Mapping[str, str] | None = None,
        renderer: BaseRenderer | None = None,
    ) -> SafeString:
        data = {key: item for key, item in self._parse_value(value).items() if key.upper() not in self.excluded_keys}

        widget_id = attrs.get("id", name) if attrs else name
        datalist_options, config_options_script = self._render_config_options(self.excluded_keys)

        html = f'''
        <div id="{widget_id}_container" class="key-value-editor" style="width: 100%; max-width: none;">
            <noscript><datalist id="{widget_id}_keys">
                {datalist_options}
            </datalist></noscript>
            <div id="{widget_id}_rows" class="key-value-rows">
        '''

        # Render existing key-value pairs
        for key, val in data.items():
            val_str = json.dumps(val) if not isinstance(val, str) else val
            html += self._render_row(widget_id, key, val_str, original_json=json.dumps(val))

        # Always add one empty row for new entries
        html += self._render_row(widget_id, "", "")

        html += f'''
            </div>
            <div style="display: flex; gap: 8px; align-items: center; margin-top: 8px;">
                <button type="button" data-add-config-row
                        style="padding: 4px 12px; cursor: pointer; background: #417690; color: white; border: none; border-radius: 4px;">
                    + Add Row
                </button>
            </div>
            <input type="hidden" name="{name}" id="{widget_id}" value="">
            {config_options_script}
        </div>
        '''
        return mark_safe(html)

    def _render_row(self, widget_id: str, key: str, value: str, original_json: str | None = None) -> str:
        from archivebox.config.common import is_sensitive_config_key

        # Sensitive keys (``*TOKEN*``, ``*SECRET*``, ``*API_KEY*``, ``*APIKEY*``) are
        # rendered write-only: the input is a password field with a placeholder
        # showing the value is set, but the raw value is NEVER sent to the browser.
        # When the user submits the form with the field left blank, the
        # ``ConfigEditorMixin.save_model`` hook re-merges the previously-saved
        # value so leaving it untouched is a no-op rather than a destructive clear.
        is_sensitive = is_sensitive_config_key(key)
        has_value = bool(value)
        if is_sensitive:
            input_type = "password"
            rendered_value = ""
            placeholder = (
                "•••••• (saved — enter new value to replace, clear by deleting row)" if has_value else "value (will be saved write-only)"
            )
            extra_attrs = ' autocomplete="off" data-sensitive="1"' + (' data-had-value="1"' if has_value else "")
        else:
            input_type = "text"
            rendered_value = self._escape(value)
            placeholder = "value"
            extra_attrs = ""
        original_attr = f' data-original-json="{self._escape(original_json)}"' if original_json is not None and not is_sensitive else ""
        return f'''
            <div class="key-value-row" style="margin-bottom: 6px;"{original_attr}>
                <div class="kv-inputs" style="display: flex; gap: 8px; align-items: center;">
                    <input type="text" class="kv-key" value="{self._escape(key)}" placeholder="KEY" list="{widget_id}_keys"
                           style="flex: 1; padding: 6px 8px; border: 1px solid light-dark(#ccc, var(--line)); border-radius: 4px; font-family: monospace; font-size: 12px;">
                    <input type="{input_type}" class="kv-value" value="{rendered_value}" placeholder="{self._escape(placeholder)}"{extra_attrs}
                           style="flex: 2; padding: 6px 8px; border: 1px solid light-dark(#ccc, var(--line)); border-radius: 4px; font-family: monospace; font-size: 12px;">
                    <datalist class="kv-value-options"></datalist>
                    <button type="button" data-remove-config-row
                            style="padding: 4px 10px; cursor: pointer; background: #ba2121; color: white; border: none; border-radius: 4px; font-weight: bold;">−</button>
                </div>
                <div class="kv-help" style="margin-top: 4px; font-size: 11px; color: light-dark(#666, var(--muted)); font-style: italic;"></div>
            </div>
        '''

    @staticmethod
    def _escape(s: object) -> str:
        """Escape HTML special chars in attribute values."""
        if not s:
            return ""
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    def value_from_datadict(
        self,
        data: QueryDict | Mapping[str, object],
        files: object,
        name: str,
    ) -> str:
        value = data.get(name, "{}")
        return value if isinstance(value, str) else "{}"


def restore_masked_config_values(config, stored):
    """Keep stored values for submitted write-only masks, not removed keys."""
    from archivebox.config.common import is_sensitive_config_key

    return {
        key: stored[key] if key in stored and value in (None, "", "********") and is_sensitive_config_key(key) else value
        for key, value in config.items()
    }


class ConfigEditorMixin(admin.ModelAdmin):
    """
    Mixin for admin classes with a config JSON field.

    Provides a key-value editor widget with autocomplete for available config keys.
    """

    config_includes_machine_settings = False
    reserve_sqlite_config_writer = False

    def config_fieldsets(self, request, fieldsets):
        # Django displays readonly model values verbatim. Omit settings entirely
        # for staff who can edit metadata or select a preset Persona.
        if request.user.is_superuser:
            return fieldsets
        return tuple(section for section in fieldsets if not {"config", "url_filters"}.intersection(section[1]["fields"]))

    @timed_admin_view
    def changeform_view(self, request, *args, **kwargs):
        return super().changeform_view(request, *args, **kwargs)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method != "POST" or not self.reserve_sqlite_config_writer:
            return super().change_view(request, object_id, form_url, extra_context)
        connection = connections[router.db_for_write(self.model)]
        if connection.vendor != "sqlite":
            return super().change_view(request, object_id, form_url, extra_context)
        # Reserve the SQLite writer before the admin reads the object and
        # its masked config; another commit would invalidate a deferred read.
        connection.ensure_connection()
        previous_mode = getattr(connection, "transaction_mode")
        setattr(connection, "transaction_mode", "IMMEDIATE")
        try:
            return super().change_view(request, object_id, form_url, extra_context)
        finally:
            setattr(connection, "transaction_mode", previous_mode)

    def config_excluded_keys(self) -> frozenset[str]:
        from archivebox.config.common import host_config_keys, RUNTIME_REPORTING_CONFIG_KEYS, UI_MANAGED_CONFIG_KEYS

        return UI_MANAGED_CONFIG_KEYS | (RUNTIME_REPORTING_CONFIG_KEYS if self.config_includes_machine_settings else host_config_keys())

    def formfield_for_dbfield(
        self,
        db_field: models.Field,
        request: HttpRequest,
        **kwargs: object,
    ) -> forms.Field | None:
        """Use KeyValueWidget for the config JSON field."""
        if db_field.name == "config":
            kwargs["widget"] = KeyValueWidget(excluded_keys=self.config_excluded_keys())
            kwargs["show_hidden_initial"] = False  # The default hidden initial exposes write-only credentials.
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request: HttpRequest, obj, form, change):
        """Preserve write-only redacted credentials on save.

        The KeyValueWidget renders sensitive keys (``*TOKEN*``, ``*SECRET*``,
        ``*API_KEY*``, ``*APIKEY*``) with an empty value + password input —
        the real value never leaves the server. On submit, an empty value
        for a sensitive key that was previously set means "leave untouched",
        not "clear it." We honor that here by re-merging the stored value
        before the row is written. Explicitly removing the row in the UI
        still clears it (the key is gone from the submitted JSON, so there's
        nothing to merge over).
        """
        if not getattr(request.user, "is_superuser", False):
            # ModelForms can update config indirectly through plugin widgets.
            # Only the separate, validated visibility choice belongs to a new
            # staff capture. Existing settings, including Share, stay intact.
            if change:
                obj.config = type(obj).objects.values_list("config", flat=True).get(pk=obj.pk)
            else:
                visibility = form.cleaned_data.get("permissions_config")
                obj.config = {"PERMISSIONS": visibility} if visibility else {}
            return super().save_model(request, obj, form, change)

        stored = {}
        # Share saves independently. Preserve the latest visibility even if
        # Save submits stale raw JSON or clears the last other setting.
        shared = change and self.opts.model_name in {"snapshot", "crawl"}
        if shared and obj.config is None:
            obj.config = {}
        if change and obj.pk and obj.config is not None:
            try:
                stored = type(obj).objects.filter(pk=obj.pk).values_list("config", flat=True).first() or {}
            except (AttributeError, DatabaseError, TypeError, ValueError):
                stored = {}
        if isinstance(obj.config, dict):
            # Preserve the original defaults even on a stale wizard POST.
            excluded = self.config_excluded_keys() | set(getattr(form, "environment_keys", ()))
            if shared:
                excluded = excluded | {"PERMISSIONS"}
            new_config = {key: value for key, value in obj.config.items() if key.upper() not in excluded}
            if isinstance(stored, dict):
                # Hidden settings cannot be overwritten or removed by unrelated
                # raw widget submissions. Preserve existing stored values.
                new_config.update({key: value for key, value in stored.items() if key.upper() in excluded})
                new_config = restore_masked_config_values(new_config, stored)
            if getattr(form, "ui_plugin_selection", None) is not None:
                # Only a validated native settings edit can update this
                # selector; free-form config and unrelated saves cannot.
                new_config["PLUGINS"] = form.ui_plugin_selection
            obj.config = new_config
        super().save_model(request, obj, form, change)


def related_preview(queryset, filters):
    """Link to the same filtered set as the preview, without counting large histories."""
    opts = queryset.model._meta
    rows = list(queryset.filter(**filters)[:4])
    return {
        "items": rows[:3],
        "more": len(rows) > 3,
        "url": reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist", query=filters),
    }


class BaseModelAdmin(DjangoObjectActions, admin.ModelAdmin):
    diagram_lookups: tuple[str, ...] = ()

    def lookup_allowed(self, lookup, value, request=None):
        # Only allow the exact relation paths linked by the diagram. Django
        # already handles the direct FK filters on the immediate children.
        return lookup in self.diagram_lookups or super().lookup_allowed(lookup, value, request=cast(HttpRequest, request))

    list_display = ("id", "created_at", "created_by")
    readonly_fields = ("id", "created_at", "modified_at")
    show_search_mode_selector = False
    change_form_template = "admin/archivebox_change_form.html"

    def get_admin_toolbar_actions(self, request, obj):
        """Return extra action button dicts for the shared change-form toolbar.

        See ``templates/admin/includes/archivebox_toolbar.html`` for the
        accepted keys. Default: no extras (toolbar renders Save/History/Delete
        plus any ``django-object-actions`` change_actions).
        """
        return []

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if (
            obj
            and not context.get("is_popup")
            and obj._meta.model_name in {"persona", "crawlschedule", "crawl", "snapshot", "archiveresult"}
        ):
            from archivebox.crawls.admin import crawl_diagram

            context["crawl_diagram"] = crawl_diagram(self.admin_site, request, obj)
        context.setdefault("archivebox_admin_actions", self.get_admin_toolbar_actions(request, obj))
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def get_default_search_mode(self) -> str:
        # The shared changelist template always asks every admin for a default
        # search mode, even when the search-mode toggle is hidden.
        return "meta"

    def get_form(
        self,
        request: HttpRequest,
        obj: models.Model | None = None,
        change: bool = False,
        **kwargs: object,
    ):
        form = super().get_form(request, obj, change=change, **kwargs)
        if self.opts.model_name in {"snapshot", "crawl", "persona"} and "config" in form.base_fields:
            # The raw editor must not offer a second visibility control.
            form.base_fields["config"].widget.excluded_keys |= {"PERMISSIONS"}
        if getattr(form, "include_core_settings", False):
            from archivebox.config.common import get_request_config

            # The provider dialog loads the ordinary Machine form during
            # first-run setup. Django builds a fresh class for each request.
            setup_editor = request.GET.get("setup") == "1" or (
                getattr(form, "system_settings", False) and not get_request_config(request).BASE_URL
            )
            setattr(form, "setup_editor", setup_editor)
        if "created_by" in form.base_fields:
            form.base_fields["created_by"].initial = request.user
        return form

    def get_urls(self):
        """Swap the per-object admin URLs from ``<path:object_id>`` to
        ``<hexuuid:object_id>`` so canonical change/delete/history URLs use the
        32-char hex form. The hyphenated form still resolves because the
        converter's regex accepts both — Django reverses through ``to_url``
        which always emits hex, so links in templates / changelists / inline
        formsets all canonicalize automatically.

        Non-UUID PKs (an ``IntegerField`` PK on some legacy table, for example)
        won't match the converter's regex and fall back to the default
        ``<path:object_id>`` patterns we still include after our swap.
        """
        info = self.opts.app_label, self.opts.model_name
        object_routes = [
            path("<hexuuid:object_id>/history/", self.admin_site.admin_view(self.history_view), name="{}_{}_history".format(*info)),
            path("<hexuuid:object_id>/delete/", self.admin_site.admin_view(self.delete_view), name="{}_{}_delete".format(*info)),
            path("<hexuuid:object_id>/change/", self.admin_site.admin_view(self.change_view), name="{}_{}_change".format(*info)),
        ]
        # Append after super().get_urls() so our patterns are the
        # *last-registered* ones with the canonical admin URL names — Django's
        # reverse() picks the later registration when names collide, which is
        # how we make ``reverse("admin:app_model_change", args=[obj.pk])``
        # emit the hex form. The original ``<path:object_id>`` routes stay in
        # place as a fallback for non-UUID PKs and for resolving inbound
        # hyphenated URLs (the ``hexuuid`` regex accepts both forms anyway).
        return super().get_urls() + object_routes
