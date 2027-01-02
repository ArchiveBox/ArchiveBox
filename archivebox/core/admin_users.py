__package__ = "archivebox.core"

from typing import cast, TYPE_CHECKING
from django.contrib.auth.models import User
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected as preview_delete_selected
from django.contrib.admin.exceptions import DisallowedModelAdminToField
from django.contrib.admin.options import TO_FIELD_VAR
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin
from django.utils.http import urlsafe_base64_encode
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect
from django.http import HttpResponseBadRequest
from django.db import DatabaseError
from django.db.models import Count, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.template.loader import render_to_string
from django.urls import reverse

from archivebox.auth.forms import validate_archive_username
from archivebox.base_models.admin import AdminActionForm
from archivebox.core.models import Snapshot
from archivebox.core.permissions import can_view_snapshots, is_superuser, scoped_records
from archivebox.exports.urls import build_snapshot_export_urls
from django_abx_search.pagination.db import preview_query_budget, preview_timed_out
from archivebox.workers.filesystem_background_jobs import enqueue_archive_user_delete
from django_permission_grid.widgets import PermissionWidget


if TYPE_CHECKING:
    from django.contrib.admin.options import _FieldsetSpec


def _recent_records(queryset):
    # The preview needs just one extra row to distinguish ten from more.
    records = list(queryset.order_by("-modified_at")[:11])
    return records[:10], "10+" if len(records) > 10 else len(records)


class CustomUserAdmin(UserAdmin):
    action_form = AdminActionForm
    sort_fields = ["id", "email", "username", "is_superuser", "last_login", "date_joined"]
    list_display = ["username", "snapshot_count_column", "id", "email", "is_superuser", "last_login", "date_joined"]
    readonly_fields = ("snapshot_set", "archiveresult_set", "tag_set", "apitoken_set", "rule_set")
    change_form_template = "admin/auth/user/change_form.html"

    def _check_username(self, request, object_id=None):
        # UserAdmin starts an atomic block before it even builds the form.
        # Check storage first so a remote HEAD never holds a database lock.
        if request.method != "POST" or not self.has_change_permission(request):
            return None
        username = request.POST.get("username", "").strip()
        if not username or (object_id and getattr(self.get_object(request, unquote(object_id)), "username", None) == username):
            return None
        try:
            validate_archive_username(username)
        except ValidationError as exc:
            self.message_user(request, exc.messages[0], messages.ERROR)
            return redirect(request.path)
        return None

    def add_view(self, request, form_url="", extra_context=None):
        return self._check_username(request) or super().add_view(request, form_url, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return self._check_username(request, object_id) or super().change_view(request, object_id, form_url, extra_context)

    # Preserve Django's default user creation form and fieldsets
    # This ensures passwords are properly hashed and permissions are set correctly
    add_fieldsets = UserAdmin.add_fieldsets

    # Extend fieldsets for change form only (not user creation)
    fieldsets = cast(
        "_FieldsetSpec",
        [
            (title, {**options, "fields": tuple(field for field in options["fields"] if field != "groups")})
            for title, options in UserAdmin.fieldsets or ()
        ]
        + [("Data", {"fields": readonly_fields})],
    )
    filter_horizontal = ()

    actions = ("delete_selected", "invite")

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "user_permissions":
            kwargs["widget"] = PermissionWidget
            kwargs["queryset"] = db_field.remote_field.model.objects.exclude(content_type__app_label="auth", content_type__model="group")
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    # The Django account editor includes staff status and permission assignments.
    def has_change_permission(self, request, obj=None):
        return cast(User, request.user).is_superuser

    def has_add_permission(self, request):
        return cast(User, request.user).is_superuser

    @admin.action(permissions=["change"], description="Create invitation links")
    def invite(self, request, queryset):
        from django.template.response import TemplateResponse
        from archivebox.auth.views import InvitationView

        links = []
        # Keep disabling passwords a separate, audited decision in Django's
        # password form. Selecting a group must never lock anyone out.
        password_users = []
        for user in queryset:
            if InvitationView.eligible(user):
                uid = urlsafe_base64_encode(str(user.pk).encode())
                token = InvitationView.token_generator.make_token(user)
                url = request.build_absolute_uri(reverse("invitation", args=[uid, token]))
                links.append((user, url))
            elif InvitationView.can_invite(user):
                password_users.append(user)
        return TemplateResponse(
            request,
            "registration/invitation.html",
            {"links": links, "password_users": password_users, "inviting": True},
        )

    delete_confirmation_template = "admin/auth/user/queue_deletion_confirmation.html"
    delete_selected_confirmation_template = "admin/auth/user/queue_bulk_deletion_confirmation.html"

    def delete_view(self, request, object_id, extra_context=None):
        if request.method != "POST":
            return super().delete_view(request, object_id, extra_context)
        to_field = request.POST.get(TO_FIELD_VAR, request.GET.get(TO_FIELD_VAR))
        if to_field and not self.to_field_allowed(request, to_field):
            raise DisallowedModelAdminToField("The field cannot be referenced.")
        obj = self.get_object(request, unquote(object_id), to_field)
        if not self.has_delete_permission(request, obj):
            raise PermissionDenied
        if obj is None:
            return getattr(self, "_get_obj_does_not_exist_redirect")(request, self.opts, object_id)
        try:
            process = enqueue_archive_user_delete(obj.pk, cast(int, request.user.pk))
        except ValidationError as error:
            return HttpResponseBadRequest(error.messages[0])
        self.message_user(request, "Account deletion queued. The worker will remove its archive data.", messages.SUCCESS)
        if cast(User, request.user).has_perm("machine.view_process"):
            return redirect("admin:machine_process_change", process.pk)
        return redirect("admin:auth_user_changelist")

    @admin.action(permissions=["delete"], description="Delete selected users")
    def delete_selected(self, request, queryset):
        if not request.POST.get("post"):
            return preview_delete_selected(self, request, queryset)
        users = list(queryset)
        if any(not self.has_delete_permission(request, user) for user in users):
            raise PermissionDenied
        try:
            for user in users:
                enqueue_archive_user_delete(user.pk, request.user.pk)
        except ValidationError as error:
            return HttpResponseBadRequest(error.messages[0])
        self.message_user(request, f"Queued {len(users)} account deletions.", messages.SUCCESS)
        return redirect("admin:auth_user_changelist")

    def get_deleted_objects(self, objs, request):
        # Show the exact accounts without loading their entire archives for a
        # confirmation. The worker checks related permissions and protection.
        names = [str(user) for user in objs]
        return names, {"users": len(names)}, set(), []

    def get_fieldsets(self, request, obj=None):
        fields = super().get_fieldsets(request, obj)
        # The raw related-record previews include keys and machine rules.
        return fields if is_superuser(request) else tuple(section for section in fields if section[0] != "Data")

    def get_queryset(self, request):
        # Only ordering by this column needs all users' counts. Keep the
        # related tables out of pagination, change forms and bulk actions.
        totals = (
            scoped_records(request.user, Snapshot.objects.filter(crawl__created_by_id=OuterRef("pk")))
            .order_by()
            .values("crawl__created_by_id")
            .annotate(total=Count("*"))
        )
        return super().get_queryset(request).alias(snapshot_count=Coalesce(Subquery(totals.values("total")), 0))

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        cl = getattr(response, "context_data", {}).get("cl")
        if cl is not None and can_view_snapshots(request):
            users = list(cl.result_list)
            # A slow badge total must leave the account list usable. Keep
            # materializing the users themselves outside the optional budget.
            counts = scoped_records(request.user, Snapshot.objects.filter(crawl__created_by_id__in=[user.pk for user in users])).order_by()
            try:
                with preview_query_budget(counts.db):
                    totals = dict(
                        counts.values("crawl__created_by_id").annotate(total=Count("*")).values_list("crawl__created_by_id", "total"),
                    )
            except DatabaseError as error:
                if not preview_timed_out(error):
                    raise
            else:
                for user in users:
                    user.snapshot_count = totals.get(user.pk, 0)
        return response

    def get_list_display(self, request):
        @admin.display(description="Export snapshots")
        def snapshot_exports(obj):
            return mark_safe(
                render_to_string(
                    "exports/snapshot_export_links.html",
                    {"export_urls": build_snapshot_export_urls({"crawl__created_by__id__exact": obj.pk})},
                    request=request,
                ),
            )

        fields = list(super().get_list_display(request))
        if not can_view_snapshots(request):
            fields.remove("snapshot_count_column")
            return fields
        return [fields[0], snapshot_exports, *fields[1:]]

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        from archivebox.auth.views import InvitationView

        if obj and self.has_change_permission(request, obj) and InvitationView.eligible(obj):
            context["can_create_invitation"] = True
        if obj and can_view_snapshots(request):
            context["snapshot_export_urls"] = build_snapshot_export_urls({"crawl__created_by__id__exact": obj.pk})
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def snapshot_count_badge(self, obj):
        snapshots_url = f"/admin/core/snapshot/?crawl__created_by__id__exact={obj.pk}"
        snapshot_count = obj.__dict__.get("snapshot_count", "—")
        snapshot_label = "snapshot" if snapshot_count == 1 else "snapshots"
        return format_html(
            (
                '<a href="{}" title="View snapshots for {}" '
                'style="display:inline-flex;align-items:center;padding:3px 8px;border-radius:4px;'
                "background:light-dark(#f7f8fa, var(--base));border:1px solid light-dark(#d0d7de, var(--line));color:light-dark(#24292f, var(--ink));font-weight:600;"
                'font-size:12px;line-height:1.2;text-decoration:none;white-space:nowrap;">'
                "{} {}</a>"
            ),
            snapshots_url,
            obj.username,
            snapshot_count,
            snapshot_label,
        )

    @admin.display(description="Snapshots", ordering="snapshot_count")
    def snapshot_count_column(self, obj):
        return self.snapshot_count_badge(obj)

    @admin.display(description="Snapshots")
    def snapshot_set(self, obj):
        records, total_count = _recent_records(obj.snapshot_set)
        return mark_safe(
            "<br/>".join(
                format_html(
                    '<code><a href="/admin/core/snapshot/{}/change"><b>[{}]</b></a></code> <b>📅 {}</b> {}',
                    snap.pk,
                    str(snap.id)[:8],
                    snap.downloaded_at.strftime("%Y-%m-%d %H:%M") if snap.downloaded_at else "pending...",
                    snap.url[:64],
                )
                for snap in records
            )
            + f'<br/><a href="/admin/core/snapshot/?crawl__created_by__id__exact={obj.pk}">{total_count} records</a>',
        )

    @admin.display(description="Archive Results")
    def archiveresult_set(self, obj):
        records, total_count = _recent_records(obj.archiveresult_set.select_related("snapshot"))
        return mark_safe(
            "<br/>".join(
                format_html(
                    '<code><a href="/admin/core/archiveresult/{}/change"><b>[{}]</b></a></code> <b>📅 {}</b> <b>📄 {}</b> {}',
                    result.pk,
                    str(result.id)[:8],
                    result.snapshot.downloaded_at.strftime("%Y-%m-%d %H:%M") if result.snapshot.downloaded_at else "pending...",
                    result.extractor,
                    result.snapshot.url[:64],
                )
                for result in records
            )
            + f'<br/><a href="/admin/core/archiveresult/?created_by__id__exact={obj.pk}">{total_count} records</a>',
        )

    @admin.display(description="Tags")
    def tag_set(self, obj):
        records, total_count = _recent_records(obj.tag_set)
        return mark_safe(
            ", ".join(
                format_html(
                    '<code><a href="/admin/core/tag/{}/change"><b>{}</b></a></code>',
                    tag.pk,
                    tag.name,
                )
                for tag in records
            )
            + f'<br/><a href="/admin/core/tag/?created_by__id__exact={obj.pk}">{total_count} records</a>',
        )

    @admin.display(description="API Tokens")
    def apitoken_set(self, obj):
        records, total_count = _recent_records(obj.apitoken_set)
        return mark_safe(
            "<br/>".join(
                format_html(
                    '<code><a href="/admin/api/apitoken/{}/change"><b>[{}]</b></a></code> {} (expires {})',
                    apitoken.pk,
                    str(apitoken.id)[:8],
                    apitoken.token_redacted[:64],
                    apitoken.expires,
                )
                for apitoken in records
            )
            + f'<br/><a href="/admin/api/apitoken/?created_by__id__exact={obj.pk}">{total_count} records</a>',
        )

    @admin.display(description="Rules")
    def rule_set(self, obj):
        records, total_count = _recent_records(obj.rule_set)
        return mark_safe(
            "<br/>".join(
                format_html(
                    '<code><a href="{}"><b>[{}]</b></a></code> {} -> {}',
                    reverse("rules:index", query={"rule": str(rule.pk)}),
                    str(rule.id)[:8],
                    rule.referenced_model,
                    rule.endpoint,
                )
                for rule in records
            )
            + format_html('<br/>{} · <a href="{}">Rules</a>', total_count, reverse("rules:index")),
        )


def register_admin(admin_site):
    admin_site.register(get_user_model(), CustomUserAdmin)
