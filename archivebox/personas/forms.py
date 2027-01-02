__package__ = "archivebox.personas"

from django.forms import ChoiceField
from typing import Any, cast
from copy import copy

from django import forms
from django.conf import settings
from django.http import QueryDict
from django.utils.functional import cached_property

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
        initial="extension",
        label="Browser Import",
        widget=forms.RadioSelect,
        choices=(
            ("extension", "Browser extension"),
            ("discovered", "Detected profiles"),
            ("custom", "Profile path"),
            ("cdp", "CDP URL"),
            ("none", "Blank Persona"),
        ),
    )
    import_discovered_profile = forms.ChoiceField(required=False, label="Detected profiles", widget=forms.RadioSelect)
    import_source = forms.CharField(required=False, widget=forms.TextInput(attrs={"autocomplete": "off", "spellcheck": "false"}))
    import_profile_name = forms.CharField(
        required=False,
        label="Profile directory",
        widget=forms.TextInput(attrs={"placeholder": "Default or Profile 1"}),
    )
    import_copy_profile = forms.BooleanField(required=False, initial=True, label="Browser profile")
    import_extract_cookies = forms.BooleanField(required=False, initial=True, label="Cookies")
    import_capture_storage = forms.BooleanField(required=False, initial=True, label="Web App State (LocalStorage, IndexedDB)")

    class Meta:
        model = Persona
        fields = ("name", "created_by", "config")

    def __init__(self, *args: Any, load_profiles: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # An ordinary edit should not scan the host or disclose its paths.
        # The wizard embeds the existing default Persona with the picker open.
        self.discovered_profiles: list[PersonaImportSource] = []
        if (
            self.instance._state.adding
            or self.setup_editor
            or load_profiles
            or self.data.get("import_mode")
            or settings.CUSTOM_TEMPLATES_ENABLED
        ):
            # Exclude the destination itself, including when validating a POST.
            destination = None if self.instance._state.adding else (self.instance.path / "chrome_profile").resolve()
            self.discovered_profiles = [profile for profile in discover_local_browser_profiles() if profile.user_data_dir != destination]
            cast(ChoiceField, self.fields["import_discovered_profile"]).choices = [
                (profile.choice_value, profile.display_label) for profile in self.discovered_profiles
            ]
        self._resolved_import_source: PersonaImportSource | None = None
        self.fields["permissions"].initial = str((self.instance.config or {}).get("PERMISSIONS") or "public").strip().lower()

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

        if import_mode in {"none", "extension"}:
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
        elif import_mode in {"custom", "cdp"}:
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

        if import_mode == "cdp" and self._resolved_import_source.kind != "cdp":
            self.add_error("import_source", "Enter an HTTP or WebSocket CDP URL.")
        elif self._resolved_import_source.kind == "cdp":
            cleaned_data["import_copy_profile"] = False
            if not (import_cookies or capture_storage):
                self.add_error(
                    "import_extract_cookies",
                    "Choose Cookies or Web App State to import.",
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
