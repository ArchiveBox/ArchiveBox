__package__ = "archivebox.core"

from django import forms
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse, reverse_lazy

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
        super().__init__(reverse_lazy("api-1:folders_autocomplete"), label="Find a folder", attrs=options)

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
            autocomplete_url=reverse_lazy("api-1:tags_autocomplete"),
            create_url=reverse_lazy("api-1:tags_create"),
            create_redirect=create_redirect,
            single_name=single_name,
        )


class InlineTagEditorWidget(tag_widgets.InlineTagEditorWidget):
    def __init__(self, *, snapshot_id, editable):
        super().__init__(
            object_id=snapshot_id,
            editable=editable,
            autocomplete_url=reverse_lazy("api-1:tags_autocomplete"),
            add_url=reverse_lazy("api-1:tags_add_to_snapshot"),
            remove_url=reverse_lazy("api-1:tags_remove_from_snapshot"),
            tag_url=reverse("admin:core_snapshot_changelist") + "?tags__id__exact=",
        )


class URLFiltersWidget(url_widgets.URLFiltersWidget):
    # Settings fields and URL controls on the same form share a single catalog.
    @property
    def media(self):
        return forms.Media()

    allowlist_label = "Limit crawl to"
    toggles = (*url_widgets.URLFiltersWidget.toggles, "only_new")

    def render(self, name, value, attrs=None, renderer=None):
        context = self.get_context(name, value, attrs)
        context.update(
            preview_url=reverse("config-url-rules-preview"),
            catalog_url=static("url-presets.json"),
            control_template="config/url_rules_control.html",
            input_class="plugin-config-input",
            persona_id=value.get("persona_id") if isinstance(value, dict) else None,
        )
        return render_to_string("config/url_filters.html", context)
