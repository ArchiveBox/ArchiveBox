"""Inspect and patch the same settings as the Machine and Persona admin pages."""

from django.http import HttpRequest, QueryDict
from ninja import Body, Router
from ninja.errors import HttpError

from archivebox.config.common import get_config, get_config_with_sources, is_sensitive_config_key
from archivebox.machine.forms import MachineAdminForm
from archivebox.machine.models import Machine
from archivebox.personas.forms import PersonaAdminForm
from archivebox.personas.models import Persona
from archivebox.plugins.forms import _plugin_config_input_name
from django_key_value_editor.fields import jsonish, schema_enum

router = Router(tags=["Config"])


@router.get("/config")
def get_settings(request: HttpRequest, persona: str | None = None, search: str = ""):
    """Read stored overrides or search editable settings by name."""
    return _settings(persona, search)


@router.patch("/config")
def patch_settings(request: HttpRequest, patch: Body[dict], persona: str | None = None, search: str = ""):
    """Patch Machine or a named Persona. Use null to inherit a setting."""
    return _settings(persona, search, patch)


def _settings(persona: str | None, search: str, patch: dict | None = None):
    if persona is not None:
        instance = Persona.find_named(persona)
        if not instance:
            raise HttpError(404, "Unknown persona. See /api/v1/personas/personas.")
        form = PersonaAdminForm(instance=instance)
    else:
        # A settings lookup must not register a new machine or write ArchiveBox.conf.
        instance = Machine.current_readonly() or (Machine.current() if patch is not None else Machine())
        form = MachineAdminForm(instance=instance)

    fields = {
        key: (plugin, prop)
        for plugin, schema in form.settings_schemas().items()
        for key, prop in schema["properties"].items()
        if not prop.get("x-sensitive") and not is_sensitive_config_key(key)
    }
    if patch is not None:
        if not patch or not patch.keys() <= fields.keys():
            raise HttpError(400, "Search for editable setting names first. Use admin for credentials.")
        # Submit only the changed fields through the admin cleaner. Replacing the
        # stored dict would erase unrelated overrides, including redacted secrets.
        data = QueryDict(mutable=True)
        data.update(form.initial)
        data["settings_editor"] = "1"
        data.setlist("settings_changed", list(patch))
        data["config"] = jsonish({k: v for k, v in (instance.config or {}).items() if k not in patch})
        if isinstance(instance, Persona):
            data["permissions"] = instance.permissions
        for key, value in patch.items():
            if value is None:
                continue
            plugin, prop = fields[key]
            name = _plugin_config_input_name(plugin, key)
            if isinstance(value, list) and schema_enum(prop):
                data.setlist(name, [jsonish(item) for item in value] or [""])
            else:
                data[name] = jsonish(value)
        bound = type(form)(data, instance=instance)
        if not bound.is_valid():
            raise HttpError(400, "Invalid settings. Check the value types and allowed options.")
        instance.config = bound.cleaned_data["config"]
        if isinstance(instance, Machine):
            instance.save(update_fields=["config", "modified_at"], strict_config_mirror=True)
        else:
            instance.save(update_fields=["config"])

    stored = {key: value for key, value in (instance.config or {}).items() if key in fields and search.upper() in key}
    result = {"persona": persona, "config": stored}
    if search or patch:
        # Distinguish saved overrides from the value actually used by the server.
        resolved = get_config_with_sources(machine=instance if isinstance(instance, Machine) else None)
        if isinstance(instance, Persona):
            effective = get_config(persona=instance, redact_sensitive=True)
            for key in fields:
                source = resolved.get(key, {}).get("source")
                if key in (instance.config or {}) and source != "Environment":
                    source = "Persona"
                resolved[key] = {"value": effective.get(key), "source": source}
        result["settings"] = {
            key: {
                **resolved.get(key, {}),
                "description": prop.get("description", ""),
                "type": prop.get("type"),
                "enum": schema_enum(prop),
            }
            for key, (_, prop) in fields.items()
            if (search and search.upper() in key) or (patch and key in patch)
        }
    return result
