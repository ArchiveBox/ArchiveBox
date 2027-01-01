__package__ = "archivebox.personas"

from django.forms import ChoiceField
from typing import Any, cast
from copy import copy

from django import forms
from django.conf import settings
from django.http import QueryDict
from django.utils.functional import cached_property
from django.utils.safestring import mark_safe

from archivebox.config.common import get_config
from archivebox.core.permissions import PERMISSIONS_CHOICES
from archivebox.plugins.forms import PLUGIN_GROUPS, PluginConfigFormMixin
from archivebox.personas.importers import (
    PersonaImportResult,
    PersonaImportSource,
    discover_local_browser_profiles,
    import_persona_from_source,
    resolve_custom_import_source,
    validate_persona_name,
)
from archivebox.personas.models import Persona


def _mode_label(title: str, description: str) -> str:
    return mark_safe(
        f'<span class="abx-import-mode-option"><strong>{title}</strong><span>{description}</span></span>',
    )


class PersonaAdminForm(PluginConfigFormMixin, forms.ModelForm):
    include_core_settings = True
    settings_scopes = {"crawl_frozen", "crawl_execution"}

    def resolve_settings(self, config):
        persona = copy(self.instance)
        persona.name = self.cleaned_data.get("name") or self.instance.name
        persona.config = config
        return get_config(persona=persona)

    # Importers are source commands, not extraction hooks on /add/. Their
    # persistent settings can be edited here without adding PLUGINS checkboxes.
    plugin_group_specs = (*PLUGIN_GROUPS, ("importers", "importers_plugins", "Importers"))

    permissions = forms.ChoiceField(
        label="Permissions",
        choices=PERMISSIONS_CHOICES,
        widget=forms.HiddenInput,
        required=True,
        help_text="Default visibility for crawls and snapshots created using this persona.",
    )
    import_mode = forms.ChoiceField(
        required=False,
        initial="none",
        label="Bootstrap this persona",
        widget=forms.RadioSelect,
        choices=(
            ("none", _mode_label("Blank Persona", "Create the persona without importing browser state yet.")),
            ("discovered", _mode_label("Use a detected profile", "Pick from Chromium profiles auto-discovered on this host.")),
            (
                "custom",
                _mode_label(
                    "Use a custom path or CDP URL",
                    "Paste an absolute Chromium path or attach to a live browser debugging endpoint.",
                ),
            ),
        ),
        help_text="These options run after the Persona row is saved, using the same backend import helpers as the CLI.",
    )
    import_discovered_profile = forms.ChoiceField(
        required=False,
        label="Autodiscovered profiles",
        widget=forms.RadioSelect,
        choices=(),
        help_text="Detected from local Chrome, Chrome Beta, Chromium, Brave, and Edge profile roots.",
    )
    import_source = forms.CharField(
        required=False,
        label="Absolute path or CDP URL",
        widget=forms.TextInput(
            attrs={
                "placeholder": "/Users/alice/Library/Application Support/Google/Chrome  or  http://127.0.0.1:9222  or  ws://127.0.0.1:9222/devtools/browser/...",
                "style": "width: 100%; font-family: monospace;",
            },
        ),
        help_text="Accepts an absolute Chromium user-data dir, an exact profile dir, or a live HTTP/WS CDP endpoint.",
    )
    import_profile_name = forms.CharField(
        required=False,
        label="Profile directory name",
        widget=forms.TextInput(
            attrs={
                "placeholder": "Default or Profile 1",
                "style": "width: 100%; font-family: monospace;",
            },
        ),
        help_text="Only used when the custom path points at a browser root containing multiple profiles.",
    )
    import_copy_profile = forms.BooleanField(
        required=False,
        initial=True,
        label="Copy browser profile into this persona",
        help_text="Copies the chosen Chromium user-data tree into `chrome_profile` for future archiving runs.",
    )
    import_extract_cookies = forms.BooleanField(
        required=False,
        initial=True,
        label="Generate `cookies.txt`",
        help_text="Extracts cookies through Chrome DevTools Protocol and writes a Netscape cookie jar for wget/curl-based plugins.",
    )
    import_capture_storage = forms.BooleanField(
        required=False,
        initial=True,
        label="Capture open-tab storage into `auth.json`",
        help_text="Snapshots currently open tab `localStorage` / `sessionStorage` values by origin. This is most useful for live CDP imports.",
    )

    class Meta:
        model = Persona
        fields = ("name", "created_by", "config")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The stock change page has browser-state tools rather than the import
        # picker. Creation, submitted choices and custom templates still use it.
        show_profile_choices = self.instance._state.adding or self.is_bound or settings.CUSTOM_TEMPLATES_ENABLED
        self.discovered_profiles = discover_local_browser_profiles() if show_profile_choices else []
        self._resolved_import_source: PersonaImportSource | None = None

        self.fields["import_mode"].widget.attrs["class"] = "abx-import-mode"
        self.fields["import_discovered_profile"].widget.attrs["class"] = "abx-profile-picker"
        self.fields["permissions"].initial = str((self.instance.config or {}).get("PERMISSIONS") or "public").strip().lower()

        if self.discovered_profiles:
            cast(ChoiceField, self.fields["import_discovered_profile"]).choices = [
                (profile.choice_value, profile.as_choice_label()) for profile in self.discovered_profiles
            ]
        else:
            cast(ChoiceField, self.fields["import_discovered_profile"]).choices = []
            self.fields["import_discovered_profile"].help_text = (
                "No local Chromium profiles were detected on this host right now. "
                "Use the custom path/CDP option if the browser data lives elsewhere."
            )

        # A successful admin POST never renders the grid. Keep binary-link
        # lookups and other presentation work out of the writer transaction.
        self._plugin_grid_persona = copy(self.instance)

    @cached_property
    def plugin_groups(self) -> list[dict[str, Any]]:
        persona = self._plugin_grid_persona
        runtime = get_config(persona=persona)
        self.settings_sources = {key: "Persona" if key in (persona.config or {}) else "System default" for key in runtime.model_dump()}
        self.build_plugin_groups(runtime)
        return self.__dict__["plugin_groups"]

    def clean_name(self) -> str:
        name = str(self.cleaned_data.get("name") or "").strip()
        is_valid, error_message = validate_persona_name(name)
        if not is_valid:
            raise forms.ValidationError(error_message)
        return self.instance.validate_name(name)

    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned_data = self.cleaned_data
        self._resolved_import_source = None

        import_mode = str(cleaned_data.get("import_mode") or "none").strip() or "none"
        manual_config = cleaned_data.get("config") or {}
        if not isinstance(manual_config, dict):
            manual_config = {}
        manual_config["PERMISSIONS"] = cleaned_data.get("permissions") or "public"
        # A name-only edit may omit the rules. Carry forward the old profile's
        # selection before resolving the new name, including an explicit clear.
        if not self.instance._state.adding and "URL_DENYLIST" not in manual_config:
            if (rules := self.instance.config_with_defaults().get("URL_DENYLIST")) is not None:
                manual_config["URL_DENYLIST"] = rules
        cleaned_data["config"] = self.merge_settings(manual_config, get_config())
        # The shared editor drops values equal to the inherited value. An
        # explicit clear must survive even if the profile is later renamed.
        field = self.config_input_name("archivebox", "URL_DENYLIST")
        changed = cast(QueryDict, self.data).getlist("settings_changed") if "settings_editor" in self.data else None
        if self.data.get(field) == "" and (changed is None or "URL_DENYLIST" in changed):
            cleaned_data["config"]["URL_DENYLIST"] = ""

        if import_mode == "none":
            return cleaned_data

        if import_mode == "discovered":
            selection = str(cleaned_data.get("import_discovered_profile") or "").strip()
            if not selection:
                self.add_error("import_discovered_profile", "Choose one of the discovered profiles to import.")
                return cleaned_data
            try:
                self._resolved_import_source = PersonaImportSource.from_choice_value(selection)
            except ValueError as err:
                self.add_error("import_discovered_profile", str(err))
                return cleaned_data
        elif import_mode == "custom":
            raw_value = str(cleaned_data.get("import_source") or "").strip()
            if not raw_value:
                self.add_error("import_source", "Provide an absolute Chromium profile path or a CDP URL.")
                return cleaned_data
            try:
                self._resolved_import_source = resolve_custom_import_source(
                    raw_value,
                    profile_dir=str(cleaned_data.get("import_profile_name") or "").strip() or None,
                )
            except ValueError as err:
                self.add_error("import_source", str(err))
                return cleaned_data
        else:
            self.add_error("import_mode", "Choose how this Persona should be bootstrapped.")
            return cleaned_data

        copy_profile = bool(cleaned_data.get("import_copy_profile"))
        import_cookies = bool(cleaned_data.get("import_extract_cookies"))
        capture_storage = bool(cleaned_data.get("import_capture_storage"))

        if self._resolved_import_source.kind == "cdp":
            if not (import_cookies or capture_storage):
                self.add_error(
                    "import_extract_cookies",
                    "CDP imports can only capture cookies and/or open-tab storage. Profile copying is not available for a remote browser endpoint.",
                )
        elif not (copy_profile or import_cookies or capture_storage):
            raise forms.ValidationError("Select at least one import action.")

        return cleaned_data

    def apply_import(self, persona: Persona) -> PersonaImportResult | None:
        if not self._resolved_import_source:
            return None

        return import_persona_from_source(
            persona,
            self._resolved_import_source,
            copy_profile=bool(self.cleaned_data.get("import_copy_profile")),
            import_cookies=bool(self.cleaned_data.get("import_extract_cookies")),
            capture_storage=bool(self.cleaned_data.get("import_capture_storage")),
        )
