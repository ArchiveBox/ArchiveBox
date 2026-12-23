__package__ = "archivebox.api"

from django import forms
from django.contrib import admin

from archivebox.base_models.admin import BaseModelAdmin

from archivebox.api.models import APIToken


class APITokenForm(forms.ModelForm):
    class Meta:
        model = APIToken
        fields = ("token", "expires", "created_by", "restricted", "permissions")

    def clean(self):
        values = super().clean()
        user = values.get("created_by")
        if values.get("permissions") or (user and not user.is_superuser):
            values["restricted"] = True
        return values


class APITokenAdmin(BaseModelAdmin):
    form = APITokenForm
    filter_horizontal = ("permissions",)

    # A key for another account delegates that account's privileges.
    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser

    list_display = ("created_at", "id", "created_by", "token_redacted", "expires", "restricted")
    sort_fields = ("id", "created_at", "created_by", "expires")
    readonly_fields = ("created_at", "modified_at")
    search_fields = ("id", "created_by__username", "token")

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
