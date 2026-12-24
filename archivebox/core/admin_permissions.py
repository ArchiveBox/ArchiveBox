from django import forms
from django.contrib import admin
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
)


class PermissionsAdminMixin:
    permission_choices = PERMISSIONS_CHOICES

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is None or request.user.is_superuser or not obj.organization_id:
            return True
        return obj.organization_id in organization_ids(request.user, f"change_{self.opts.model_name}")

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
            }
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
            ]
        )
        if request.method == "GET":
            value = f"org:{record.organization_id}" if record.organization_id else f"user:{owner_id}"
            return JsonResponse(
                {
                    "owner": value,
                    "choices": choices.choices,
                    "label": str(record.organization or record.owner or record.created_by or "—"),
                    "url": self.share_url(request, record, record.permissions),
                }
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
