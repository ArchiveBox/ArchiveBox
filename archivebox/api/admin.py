__package__ = "archivebox.api"

from django import forms
from django.contrib import admin

from archivebox.base_models.admin import BaseModelAdmin

from archivebox.api.models import APIToken
from archivebox.core.admin_permissions import SuperuserAdminMixin
from django_permission_grid.widgets import PermissionWidget


class APITokenForm(forms.ModelForm):
    class Meta:
        model = APIToken
        fields = ("token", "expires", "created_by", "restricted", "permissions")

    def clean(self):
        values = super().clean() or {}
        user = values.get("created_by")
        if values.get("permissions") or (user and not user.is_superuser):
            values["restricted"] = True
        return values


class APITokenAdmin(SuperuserAdminMixin, BaseModelAdmin):
    form = APITokenForm

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "created_by":
            kwargs["queryset"] = db_field.remote_field.model.objects.filter(is_active=True, is_staff=True)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "permissions":
            kwargs["widget"] = PermissionWidget
            # The grid groups permissions by model, so load each content type with its permissions.
            kwargs["queryset"] = db_field.remote_field.model.objects.select_related("content_type")
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    list_display = ("created_at", "id", "created_by", "token_redacted", "expires", "restricted")
    sort_fields = ("id", "created_at", "created_by", "expires")
    readonly_fields = ("created_at", "modified_at")
    search_fields = ("id", "created_by__username", "token")
    search_operator_fields = ("id", "created_by__username", "created_at", "expires")

    fieldsets = (
        (
            "Token",
            {
                "fields": ("token", "expires"),
                "classes": ("card",),
            },
        ),
        (
            "Owner",
            {
                "fields": ("created_by", "restricted", "permissions"),
                "classes": ("card",),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
    )

    list_filter = ("created_by",)
    ordering = ["-created_at"]
    list_per_page = 100


def register_admin(admin_site: admin.AdminSite) -> None:
    admin_site.register(APIToken, APITokenAdmin)
