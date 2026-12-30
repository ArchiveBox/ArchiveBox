__package__ = "archivebox.core"

import re
from django import forms
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse

from django_record_picker.widgets import RecordPicker
from django_tag_editor import widgets as tag_widgets
from django_url_rules import widgets as url_widgets


class FolderPicker(RecordPicker):
    # The base templates load these assets once for both forms and list actions.
    @property
    def media(self):
        return forms.Media()

    def __init__(self, attrs=None, *, destination=False, exclude=None):
        options = dict(attrs or {})
        if destination:
            options["data-picker-destination"] = "true"
        if exclude:
            options["data-picker-exclude"] = str(exclude)
        super().__init__("/api/v1/core/folders/autocomplete/", label="Find a folder", attrs=options)

    def format_value(self, value):
        from django_compact_uuid import compact_uuid

        values = super().format_value(value)
        try:
            return [str(compact_uuid(item)) if item else "" for item in values]
        except ValueError:
            return values  # The field reports invalid submitted UUIDs.

    def selected_choices(self, iterator, queryset):
        from archivebox.core.models import Folder

        return ((item["id"], item["name"]) for item in Folder.picker_choices(queryset, visible=iterator.queryset))


class TagEditorWidget(tag_widgets.TagEditorWidget):
    @property
    def media(self):
        return forms.Media()

    def __init__(self, attrs=None, *, create_redirect=None, single_name=False):
        from archivebox.core.models import Tag

        super().__init__(
            attrs,
            queryset=Tag.objects.all(),
            autocomplete_url="/api/v1/core/tags/autocomplete/",
            create_url="/api/v1/core/tags/create/",
            create_redirect=create_redirect,
            single_name=single_name,
        )


class InlineTagEditorWidget(tag_widgets.InlineTagEditorWidget):
    def __init__(self, *, snapshot_id, editable):
        super().__init__(
            object_id=snapshot_id,
            editable=editable,
            autocomplete_url="/api/v1/core/tags/autocomplete/",
            add_url="/api/v1/core/tags/add-to-snapshot/",
            remove_url="/api/v1/core/tags/remove-from-snapshot/",
            tag_url="/admin/core/snapshot/?tags__id__exact=",
        )


class URLFiltersWidget(url_widgets.URLFiltersWidget):
    # Settings fields and URL controls on the same form share a single catalog.
    @property
    def media(self):
        return forms.Media()

    def render(self, name, value, attrs=None, renderer=None):
        value = value if isinstance(value, dict) else {}
        attrs = dict(attrs or {})
        attrs["id"] = re.sub(r"[^A-Za-z0-9_]", "_", str(attrs.get("id", name))) or name
        context = self.get_context(name, value, attrs)
        context["fields"][0]["label"] = "Limit crawl to"
        context.update(
            preview_url=reverse("config-url-rules-preview"),
            catalog_url=static("url-presets.json"),
            control_template="config/url_rules_control.html",
            input_class="plugin-config-input",
            persona_id=value.get("persona_id"),
            only_new=value.get("only_new"),
            show_toggles=True,
        )
        return render_to_string("config/url_filters.html", context)

    def value_from_datadict(self, data, files, name):
        value = super().value_from_datadict(data, files, name)
        value["only_new"] = data.get(f"{name}_only_new") in ("1", "on", "true")
        return value
