from django import forms
from django.contrib import admin
from django.contrib.admin.options import ActionLocation
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from archivebox.core.models import Organization, Snapshot
from archivebox.core.routes_util import build_snapshot_detail_url, build_web_url
from archivebox.core.permissions import (
    PERMISSIONS_CHOICES,
    PERMISSIONS_META,
    normalize_permissions,
    organization_ids,
    render_permission_icon,
    scoped_records,
)


class OrganizationAdminMixin:
    def get_queryset(self, request):
        return scoped_records(request.user, super().get_queryset(request))

    def _allowed(self, request, obj, action):
        if obj is None or request.user.is_superuser:
            return True
        return scoped_records(request.user, self.model.objects.filter(pk=obj.pk), action).exists()

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and self._allowed(request, obj, "view")

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and self._allowed(request, obj, "change")

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and self._allowed(request, obj, "delete")

    def response_action(self, request, queryset, action_location=ActionLocation.CHANGE_LIST):
        # Django checks permissions on the model for bulk actions. Intersect
        # the selected rows once in SQL instead of checking each object.
        if not request.user.is_superuser:
            actions = request.POST.getlist("action")
            try:
                name = actions[int(request.POST.get("index", 0))]
            except (IndexError, ValueError):
                raise PermissionDenied
            action = self.get_action(name, action_location)
            permissions = getattr(action.func, "allowed_permissions", ()) if action else ()
            if "view" not in permissions:
                required = "delete" if "delete" in permissions else "change"
                if not request.user.has_perm(f"{self.opts.app_label}.{required}_{self.opts.model_name}"):
                    raise PermissionDenied
                queryset = scoped_records(request.user, queryset, required)
        return super().response_action(request, queryset, action_location=action_location)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and not request.user.is_superuser:
            if self.opts.model_name in {"crawl", "crawlschedule"}:
                return (*fields, "organization", "created_by")
            if self.opts.model_name == "archiveresult":
                # The parent determines access. Editing output metadata must
                # never reassign an existing result to another owner.
                return (*fields, "snapshot")
        return fields

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser:
            related = db_field.related_model
            if db_field.name == "created_by":
                kwargs["queryset"] = related.objects.filter(pk=request.user.pk)
            elif db_field.name == "organization":
                ids = organization_ids(request.user, f"add_{self.opts.model_name}", app_label=self.opts.app_label)
                kwargs["queryset"] = related.objects.filter(pk__in=ids)
            elif related._meta.model_name in {"snapshot", "folder", "crawl", "crawlschedule", "persona"}:
                rows = kwargs.get("queryset", related.objects.all())
                if related._meta.model_name == "persona" and not request.user.has_perm("personas.view_persona"):
                    kwargs["queryset"] = rows.filter(permissions="public")
                else:
                    kwargs["queryset"] = scoped_records(request.user, rows)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not request.user.is_superuser:
            if change and not self.has_change_permission(request, obj):
                raise PermissionDenied
            if not change:
                if hasattr(obj, "created_by_id"):
                    obj.created_by = request.user
                if self.opts.model_name == "snapshot":
                    org = obj.crawl.organization_id
                elif self.opts.model_name == "archiveresult":
                    org = obj.snapshot.organization_id
                else:
                    org = obj.organization_id
                if (
                    org
                    and not organization_ids(request.user, f"add_{self.opts.model_name}", app_label=self.opts.app_label)
                    .filter(pk=org)
                    .exists()
                ):
                    raise PermissionDenied
        super().save_model(request, obj, form, change)


class PermissionsAdminMixin(OrganizationAdminMixin):
    permission_choices = PERMISSIONS_CHOICES

    def get_urls(self):
        return [
            path(
                "<path:object_id>/set-permissions/",
                self.admin_site.admin_view(self.set_permissions_view),
                name=f"core_{self.opts.model_name}_set_permissions",
            ),
            *super().get_urls(),
        ]

    def set_permissions_view(self, request, object_id):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        record = get_object_or_404(self.model, pk=object_id)
        if not self.has_change_permission(request, record):
            raise PermissionDenied
        if request.method == "GET" or "owner" in request.POST:
            return self.edit_owner(request, record)

        permissions = (request.POST.get("permissions") or "").strip().lower()
        if permissions not in dict(self.permission_choices):
            return HttpResponseBadRequest("Invalid permissions value")
        if isinstance(record, Snapshot):
            record.config = {**record.config, "PERMISSIONS": permissions}
            record.ensure_permissions_config()
            if not record.safe_update({"config": record.config, "modified_at": timezone.now()}, refresh=False):
                return JsonResponse({"error": "Reload to see the latest changes."}, status=409)
            permissions = record.config["PERMISSIONS"]
        else:
            record.permissions = permissions
            record.save(update_fields=["permissions"])
        icon, label, fg, bg = PERMISSIONS_META[permissions]
        return JsonResponse(
            {
                "permissions": permissions,
                "icon": icon,
                "label": label,
                "fg": fg,
                "bg": bg,
                "url": self.share_url(request, record, permissions),
            },
        )

    def share_url(self, request, record, permissions):
        if permissions == "private":
            return None
        if isinstance(record, Snapshot):
            return build_snapshot_detail_url(record, request=request)
        return build_web_url(f"/public/?folder={record.pk}", request=request)

    def edit_owner(self, request, record):
        # Load targets only for the open menu, never for every result row.
        user = request.user
        creator_id = record.crawl.created_by_id if isinstance(record, Snapshot) else record.created_by_id
        owner_id = record.owner_id or creator_id
        current = record.organization.owner_id if record.organization_id else owner_id
        if not user.is_superuser and current != user.pk:
            if request.method == "GET":
                return JsonResponse({"url": self.share_url(request, record, record.permissions)})
            raise PermissionDenied
        organizations = Organization.objects.order_by("name")
        if not user.is_superuser:
            organizations = organizations.filter(owner=user)
        users = get_user_model().objects.filter(is_active=True, is_staff=True).order_by("username")
        if not user.has_perm("auth.view_user"):
            users = users.filter(pk=user.pk)
        choices = forms.ChoiceField(
            choices=[
                ("Users", [(f"user:{pk}", name) for pk, name in users.values_list("pk", "username")]),
                ("Organizations", [(f"org:{pk}", name) for pk, name in organizations.values_list("pk", "name")]),
            ],
        )
        if request.method == "GET":
            value = f"org:{record.organization_id}" if record.organization_id else f"user:{owner_id}"
            return JsonResponse(
                {
                    "owner": value,
                    "choices": choices.choices,
                    "label": str(record.organization or record.owner or record.created_by or "—"),
                    "url": self.share_url(request, record, record.permissions),
                },
            )
        try:
            target = choices.clean(request.POST["owner"])
        except forms.ValidationError:
            return HttpResponseBadRequest("Invalid owner")
        kind, pk = target.split(":")
        # Preserve creator attribution and storage paths. A concurrent transfer
        # must invalidate this write instead of handing off the new owner's data.
        rows = self.model.objects.filter(pk=record.pk, owner_id=record.owner_id, organization_id=record.organization_id)
        changes = {
            "organization_id": int(pk) if kind == "org" else None,
            "owner_id": int(pk) if kind == "user" and int(pk) != creator_id else None,
        }
        if isinstance(record, Snapshot):
            rows = rows.filter(crawl__created_by_id=creator_id, modified_at=record.modified_at)
            changes["modified_at"] = timezone.now()
        else:
            rows = rows.filter(created_by_id=creator_id)
        if not rows.update(**changes):
            return JsonResponse({"error": "Reload to see the latest changes."}, status=409)
        self.log_change(request, record, f"Changed owner to {target}.")
        return JsonResponse({"owner": target})

    def snapshot_permissions_choices(self):
        return [(value, label, PERMISSIONS_META[value][0]) for value, label in self.permission_choices]

    @admin.display(
        description=format_html('<span title="Visibility" aria-label="Visibility">{}</span>', render_permission_icon("private")),
        ordering="permissions",
    )
    def permissions_badge(self, obj):
        permissions = obj.__dict__.get("snapshot_permissions")
        if permissions is None:
            permissions = obj.permissions
        permissions = normalize_permissions(permissions)
        icon, label, _, _ = PERMISSIONS_META[permissions]
        return format_html(
            '<span class="snapshot-permissions-quick" data-current-permissions="{}" data-permissions-url="{}">'
            '<button type="button" class="snapshot-permissions-button snapshot-permissions-{}" title="{}" aria-label="Change {} permissions: {}" aria-haspopup="menu" aria-expanded="false">'
            '<span class="snapshot-permissions-icon" aria-hidden="true">{}</span>'
            "</button></span>",
            permissions,
            reverse(f"{self.admin_site.name}:core_{self.opts.model_name}_set_permissions", args=[obj.pk]),
            permissions,
            label,
            self.opts.model_name,
            label,
            icon,
        )
