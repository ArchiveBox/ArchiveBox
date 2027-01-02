from typing import cast
from django.forms import ModelChoiceField
from copy import copy

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, Max, OuterRef, Field, QuerySet
from django.http import JsonResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.urls import path

from archivebox.base_models.admin import AdminActionForm
from archivebox.core.permissions import can_manage_sharing, scoped_records
from archivebox.core.admin_permissions import PermissionsAdminMixin
from archivebox.core.models import Folder, Snapshot
from archivebox.core.widgets import FolderPicker
from django_smart_folders.admin import SmartFolderAdminMixin
from archivebox.plugins.discovery import get_snapshot_list_views
from archivebox.plugins.documentation import get_plugin_documentation
from django_compact_uuid import compact_uuid


# Only human-facing models with deliberately safe labels/search fields can be
# browsed here. Keep historical predicates on other relations readable/editable
# structurally without publishing join rows, processes, import jobs or Rules.
RELATED_CHOICES = {
    "auth.user": ("username",),
    "core.folder": ("name",),
    "core.tag": ("name",),
    "crawls.crawl": ("label",),
    "crawls.crawlschedule": ("label", "schedule"),
    "personas.persona": ("name",),
}


class FolderForm(forms.ModelForm):
    class Meta:
        model = Folder
        fields = ("name", "parent", "rules")

    def clean_rules(self):
        rules = self.cleaned_data["rules"]
        if isinstance(rules, dict) and "viewer" in rules:
            viewer = rules["viewer"]
            # A plugin can be uninstalled after the folder was saved. Allow
            # an unchanged choice on moves, but only offer registered views.
            if not isinstance(viewer, str) or (
                viewer not in get_snapshot_list_views() and viewer != (self.instance.rules or {}).get("viewer")
            ):
                raise ValidationError("Choose an available viewer.")
        return rules


class FolderAdmin(SmartFolderAdminMixin, PermissionsAdminMixin):
    action_form = AdminActionForm
    permission_choices = cast(Field, Folder._meta.get_field("permissions")).choices
    change_form_template = "admin/archivebox_change_form.html"
    change_list_template = "admin/core/folder/change_list.html"
    list_display = ("name", "permissions_badge", "parent_name", "position", "created_by")
    list_select_related = ("parent", "created_by")
    list_editable = ("position",)
    search_fields = ("name",)

    def get_queryset(self, request):
        folders = super().get_queryset(request)
        if request.user.is_superuser:
            return folders
        # A child grant conveys no access to its parent. Check once in the
        # list/export query and leave the actual relationship intact on save.
        return folders.annotate(parent_visible=Exists(folders.filter(pk=OuterRef("parent_id"))))

    @admin.display(description="Parent")
    def parent_name(self, obj):
        return obj.parent if getattr(obj, "parent_visible", True) else None

    def get_fields(self, request, obj=None):
        fields = ("rules", "position", "created_by")
        if not obj or not obj.parent_id or getattr(obj, "parent_visible", True):
            fields = ("parent", *fields)
        if obj is None or "permissions" in self.get_readonly_fields(request, obj):
            return ("name", "permissions", *fields)
        return ("name", *fields)

    readonly_fields = ("created_by",)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def get_urls(self):
        return [
            path("export.<str:format>", self.admin_site.admin_view(self.export_folders), name="core_folder_export"),
            path("save/", self.admin_site.admin_view(self.save_folder), name="core_folder_save"),
            path("move/", self.admin_site.admin_view(self.move_folder), name="core_folder_move"),
            path("remove/", self.admin_site.admin_view(self.delete_folder), name="core_folder_remove"),
            *super().get_urls(),
        ]

    def export_folders(self, request, format):
        from archivebox.exports.views import model_export_response

        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        folders = self.get_changelist_instance(request).get_queryset(request).select_related("parent", "created_by")
        return model_export_response(request, folders, format, name="folders")

    def delete_folder(self, request):
        empty_only = request.GET.get("intent") == "empty_only" or request.POST.get("intent") == "empty_only"
        if request.method != "POST" and not (request.method == "GET" and empty_only):
            return HttpResponseNotAllowed(["POST"])
        try:
            folder_id = compact_uuid((request.GET if request.method == "GET" else request.POST).get("folder_id", ""))
        except ValueError:
            return JsonResponse({"error": "Invalid folder."}, status=400)
        if request.method == "GET":
            folder = get_object_or_404(self.get_queryset(request), pk=folder_id)
            snapshot_admin = self.admin_site.get_model_admin(Snapshot)
            can_delete_snapshots = snapshot_admin.has_view_or_change_permission(request) and snapshot_admin.has_delete_permission(request)
            if not (
                self.has_view_or_change_permission(request, folder) or self.has_delete_permission(request, folder) or can_delete_snapshots
            ):
                raise PermissionDenied
            has_snapshots, has_children = self.removal_state(folder)
            return JsonResponse(
                {
                    "has_snapshots": has_snapshots,
                    "has_children": has_children,
                    "can_delete": self.has_delete_permission(request, folder),
                },
            )
        with transaction.atomic():
            folder = get_object_or_404(Folder.objects.select_for_update(), pk=folder_id)
            if not self.has_delete_permission(request, folder):
                raise PermissionDenied
            try:
                folder.validate_deletion()
            except ValidationError as error:
                return JsonResponse({"error": " ".join(error.messages)}, status=400)
            has_snapshots, has_children = self.removal_state(folder)
            if has_snapshots:
                return JsonResponse(
                    {"error": "Delete snapshots first and wait for their removal before deleting this folder."},
                    status=409,
                )
            if has_children:
                return JsonResponse({"error": "Move or delete child folders first."}, status=409)
            try:
                self.log_deletions(request, cast(QuerySet, [folder]))
                self.delete_model(request, folder)
            except ValidationError as error:
                return JsonResponse({"error": " ".join(error.messages)}, status=400)
        return JsonResponse({"deleted": True})

    @staticmethod
    def removal_state(folder):
        has_children = folder.children.exists()
        # No changelist filters, cached counts or deletion-state exclusions.
        has_snapshots = Snapshot.objects.filter(folder=folder).exists()
        if not has_snapshots and (folder.is_smart or has_children):
            from archivebox.core.smart_folders import RuleQuery

            compiler = RuleQuery()
            current = compiler.folders[str(folder.pk)]
            if current.rules:
                current.rules = {key: value for key, value in current.rules.items() if key != "limit"}
            has_snapshots = Snapshot.objects.filter(compiler.folder(folder.pk)).exists()
        return has_snapshots, has_children

    def validate_empty_removal(self, folder):
        folder.validate_deletion()
        has_snapshots, has_children = self.removal_state(folder)
        if has_snapshots:
            raise ValidationError("Delete snapshots first and wait for their removal before deleting this folder.")
        if has_children:
            raise ValidationError("Move or delete child folders first.")

    def delete_model(self, request, obj):
        with transaction.atomic():
            locked = get_object_or_404(Folder.objects.select_for_update(), pk=obj.pk)
            self.validate_empty_removal(locked)
            super().delete_model(request, locked)

    def get_deleted_objects(self, objs, request):
        deleted, counts, perms, protected = super().get_deleted_objects(objs, request)
        for folder in objs:
            try:
                self.validate_empty_removal(folder)
            except ValidationError as error:
                protected.extend(error.messages)
        return deleted, counts, perms, protected

    def delete_queryset(self, request, queryset):
        with transaction.atomic():
            folders = list(queryset.select_for_update())
            for folder in folders:
                self.validate_empty_removal(folder)
            for folder in folders:
                folder.delete()

    preview_fields = ("id", "title", "url", "created_at")
    preview_key = "snapshots"
    related_choices = RELATED_CHOICES

    def preview_queryset(self, request, record_admin, using):
        return scoped_records(request.user, Snapshot.objects.using(using))

    def preview_row(self, obj):
        return {"title": obj.title_stripped, "domain": obj.domain, "date": obj.created_at.date().isoformat()}

    def search_rule_related(self, queryset, query, fields):
        if queryset.model._meta.label_lower == "core.tag":
            from archivebox.core.tag_util import get_matching_tags

            return queryset.filter(pk__in=get_matching_tags(query).order_by().values("pk"))
        return super().search_rule_related(queryset, query, fields)

    def rule_related_label(self, obj, fields):
        label = super().rule_related_label(obj, fields)
        if obj._meta.label_lower == "crawls.crawl":
            date = obj.created_at.strftime("%Y-%m-%d %H:%M") if obj.created_at else ""
            return " · ".join(part for part in (label or "Crawl", date) if part)
        if obj._meta.label_lower == "crawls.crawlschedule":
            return " · ".join(part for part in (label, obj.schedule) if part)
        return label

    def rule_context(self, current):
        owner_html = ""
        if current and current.is_default:
            plugin = current.plugin
            owner_html = render_to_string(
                "core/plugin_owner.html",
                {"plugin": plugin, "url": get_plugin_documentation(plugin)["docs_url"] if plugin else "", "show_label": True},
            )
        return {"owner_html": owner_html}

    def move_folder(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_change_permission(request):
            raise PermissionDenied
        folder_id, target_id = request.POST.get("folder_id", ""), request.POST.get("target_id", "")
        placement = request.POST.get("placement", "inside")
        try:
            folder_id = compact_uuid(folder_id)
            target_id = compact_uuid(target_id) if target_id else None
        except ValueError:
            return JsonResponse({"error": "Invalid folder move."}, status=400)
        if placement not in {"inside", "before", "after"}:
            return JsonResponse({"error": "Invalid folder move."}, status=400)
        with transaction.atomic():
            folder = get_object_or_404(scoped_records(request.user, Folder.objects.all(), "change"), pk=folder_id)
            target = get_object_or_404(scoped_records(request.user, Folder.objects.all(), "change"), pk=target_id) if target_id else None
            if target == folder or (not target and placement != "inside"):
                return JsonResponse({"error": "Choose another folder."}, status=400)
            parent_id = target.pk if placement == "inside" and target else target.parent_id if target else None
            # A move changes the audience inherited from the parent. A grant
            # to a sibling does not grant access to that sibling's parent.
            if parent_id != folder.parent_id:
                if not can_manage_sharing(folder, request.user):
                    raise PermissionDenied
                if parent_id and not scoped_records(request.user, Folder.objects.all(), "change").filter(pk=parent_id).exists():
                    raise PermissionDenied
                folder.parent_id = parent_id
            try:
                folder.full_clean()
            except ValidationError as error:
                return JsonResponse({"error": " ".join(error.messages)}, status=400)
            siblings = list(
                scoped_records(request.user, Folder.objects.all(), "change").filter(parent_id=folder.parent_id).exclude(pk=folder.pk),
            )
            index = (
                len(siblings)
                if placement == "inside" or target is None
                else next(i for i, sibling in enumerate(siblings) if sibling.pk == target.pk)
            )
            if placement == "after":
                index += 1
            siblings.insert(index, folder)
            folder.save()
            for index, sibling in enumerate(siblings):
                sibling.position = index
            Folder.objects.bulk_update(siblings, ["position"])
        return JsonResponse({"id": str(folder.pk)})

    def rename_folder(self, request, folder):
        from archivebox.core.templatetags.core_tags import folder_display_name

        # Name-based smart-folder rules can change when a folder is renamed,
        # so keep the normal validation and membership hooks but write only the name.
        folder.name = request.POST.get("name", "")
        try:
            with transaction.atomic(using=folder._state.db):
                folder.save(update_fields=["name"])
        except ValidationError as error:
            return JsonResponse({"error": " ".join(error.messages)}, status=400)
        except IntegrityError:
            return JsonResponse({"error": "A folder with this name already exists here."}, status=400)

        return JsonResponse(
            {
                "name": folder.name,
                "display": folder_display_name(folder.name),
                "path_label": Folder.picker_choices([folder], visible=self.get_queryset(request))[0]["name"],
            },
        )

    def save_folder(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        folder_id = request.POST.get("folder_id", "")
        try:
            folder_id = compact_uuid(folder_id) if folder_id else None
        except ValueError:
            return JsonResponse({"error": "Invalid folder."}, status=400)
        folder = get_object_or_404(Folder, pk=folder_id) if folder_id else None
        allowed = self.has_change_permission(request, folder) if folder else self.has_add_permission(request)
        if not allowed:
            raise PermissionDenied
        if request.POST.get("rename") == "1":
            if not folder:
                return JsonResponse({"error": "Choose a folder to rename."}, status=400)
            return self.rename_folder(request, folder)
        form = FolderForm(request.POST, instance=folder)
        if folder and not can_manage_sharing(folder, request.user):
            # Editing smart folder rules must retain the existing parent,
            # including when that parent is outside the editor's own tree.
            del form.fields["parent"]
        else:
            cast(ModelChoiceField, form.fields["parent"]).queryset = scoped_records(request.user, Folder.objects.all(), "change")
        if not form.is_valid():
            return JsonResponse({"error": " ".join(str(error) for errors in form.errors.values() for error in errors)}, status=400)
        folder = form.save(commit=False)
        if not folder_id:
            last_position = Folder.objects.filter(parent=folder.parent).aggregate(last=Max("position"))["last"]
            folder.position = last_position + 1 if last_position is not None else 0
        self.save_model(request, folder, form, change=bool(folder_id))
        result = {
            "id": str(folder.pk),
            "name": folder.name,
            "path_label": Folder.picker_choices([folder], visible=self.get_queryset(request))[0]["name"],
        }
        if request.POST.get("refresh_tree") == "1":
            from archivebox.core.sidebar import sidebar_page

            page_request = copy(request)
            page_request.GET = request.GET.copy()
            page_request.GET["folder"] = str(folder.pk)
            page_request.GET.pop("cursor", None)
            page = sidebar_page(page_request, mode="folders", folder_tree=Folder.tree(folders=self.get_queryset(request)))
            result["folder_html"] = render_to_string(
                "core/folder_tree.html",
                {"folder_tree": page["sidebar_folder_tree"], "selected_folder": request.GET.get("folder", "")},
                request=request,
            )
            result["folder_next"] = page["sidebar_next"]
        return JsonResponse(result)

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "permissions":
            kwargs["widget"] = forms.HiddenInput
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "parent":
            folder_id = request.resolver_match.kwargs.get("object_id")
            kwargs["widget"] = FolderPicker(exclude=folder_id)
            if folder_id:
                kwargs["queryset"] = Folder.objects.exclude(pk__in=Folder.subtree_ids(folder_id))
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
