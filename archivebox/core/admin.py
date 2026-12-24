__package__ = "archivebox.core"

from django import forms
from django.contrib import admin
from django.contrib.auth import get_user_model


from archivebox.core.models import Snapshot, ArchiveResult, Tag, Folder, Organization, OrganizationMembership
from archivebox.core.admin_folders import FolderAdmin
from archivebox.core.admin_tags import TagAdmin
from archivebox.core.admin_snapshots import SnapshotAdmin
from archivebox.core.admin_archiveresults import ArchiveResultAdmin
from archivebox.core.admin_users import CustomUserAdmin
from archivebox.core.widgets import PermissionWidget


class OrganizationForm(forms.ModelForm):
    class Meta:
        model = Organization
        fields = ("name", "owner")

    def clean_name(self):
        name = self.cleaned_data["name"].lower()
        # TODO: reserve historical names when renaming becomes available.
        if get_user_model().objects.filter(username__iexact=name).exists():
            raise forms.ValidationError("That name belongs to a user.")
        return name


class MembershipForm(forms.ModelForm):
    class Meta:
        model = OrganizationMembership
        fields = ("user", "permissions")
        widgets = {"permissions": PermissionWidget()}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "permissions" in self.fields:
            field = self.fields["permissions"]
            field.queryset = field.queryset.select_related("content_type")

    def clean_permissions(self):
        grants = self.cleaned_data["permissions"]
        codes = {grant.codename for grant in grants}
        for grant in grants:
            model = grant.content_type.model
            if grant.codename in {f"change_{model}", f"delete_{model}"} and f"view_{model}" not in codes:
                raise forms.ValidationError(f"Include View for {grant.content_type.name}.")
        return grants


class MembershipInline(admin.StackedInline):
    model = OrganizationMembership
    form = MembershipForm
    extra = 0
    verbose_name = "member"
    verbose_name_plural = "members"


class OrganizationAdmin(admin.ModelAdmin):
    change_form_template = "admin/archivebox_change_form.html"
    form = OrganizationForm
    list_display = ("name", "owner")
    list_select_related = ("owner",)
    search_fields = ("name", "owner__username")
    inlines = (MembershipInline,)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset if request.user.is_superuser else queryset.filter(owner=request.user)

    def get_readonly_fields(self, request, obj=None):
        # Existing names and owners stay fixed until we support org transfers and renames.
        return ("name", "owner") if obj else ()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "owner":
            staff = get_user_model().objects.filter(is_active=True, is_staff=True)
            kwargs["queryset"] = staff if request.user.is_superuser else staff.filter(pk=request.user.pk)
            kwargs["initial"] = request.user.pk
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


def register_admin(admin_site):
    from django.contrib.auth.admin import GroupAdmin
    from django.contrib.auth.models import Group

    admin_site.register(get_user_model(), CustomUserAdmin)
    admin_site.register(Group, GroupAdmin)
    admin_site.register(ArchiveResult, ArchiveResultAdmin)
    admin_site.register(Snapshot, SnapshotAdmin)
    admin_site.register(Tag, TagAdmin)
    admin_site.register(Folder, FolderAdmin)
    admin_site.register(Organization, OrganizationAdmin)
