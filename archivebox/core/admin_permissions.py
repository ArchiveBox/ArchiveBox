from typing import cast
from django.contrib.auth.models import User
from smtplib import SMTPException

from django import forms
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.contrib import admin, messages
from django.contrib.admin.options import ActionLocation
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from archivebox.core.models import Folder, ShareInvitation, Snapshot
from archivebox.core.routes_util import build_admin_url, build_snapshot_detail_url, build_web_url
from archivebox.core.permissions import (
    is_superuser,
    PERMISSIONS_CHOICES,
    PERMISSIONS_META,
    can_manage_sharing,
    folder_descendants,
    sharing_owner,
    normalize_permissions,
    render_permission_icon,
    scoped_records,
    superuser_required,
)


class SuperuserAdminMixin(admin.ModelAdmin):
    """Only server administrators manage keys and host resources."""

    def get_urls(self):
        from django.urls import URLPattern

        # Custom model routes can bypass Django's change-list checks.
        urls = super().get_urls()
        for pattern in urls:
            if isinstance(pattern, URLPattern):
                pattern.callback = superuser_required(pattern.callback)
        return urls

    def has_module_permission(self, request):
        return is_superuser(request)

    def has_view_permission(self, request, obj=None):
        return is_superuser(request)

    def has_add_permission(self, request):
        return is_superuser(request)

    def has_change_permission(self, request, obj=None):
        return is_superuser(request)

    def has_delete_permission(self, request, obj=None):
        return is_superuser(request)


class ScopedAdminMixin(admin.ModelAdmin):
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
        if not cast(User, request.user).is_superuser:
            actions = request.POST.getlist("action")
            try:
                name = actions[int(request.POST.get("index", 0))]
            except (IndexError, ValueError):
                raise PermissionDenied
            action = self.get_action(name, action_location)
            permissions = getattr(action.func, "allowed_permissions", ()) if action else ()
            if "view" not in permissions:
                required = "delete" if "delete" in permissions else "change"
                if not cast(User, request.user).has_perm(f"{self.opts.app_label}.{required}_{self.opts.model_name}"):
                    raise PermissionDenied
                queryset = scoped_records(request.user, queryset, required)
        return super().response_action(request, queryset, action_location=action_location)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and not cast(User, request.user).is_superuser:
            if self.opts.model_name in {"crawl", "crawlschedule"}:
                return (*fields, "created_by")
            if self.opts.model_name == "archiveresult":
                # The parent determines access. Editing output metadata must
                # never reassign an existing result to another owner.
                return (*fields, "snapshot")
        return fields

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not cast(User, request.user).is_superuser:
            related = db_field.related_model
            if db_field.name == "created_by":
                kwargs["queryset"] = related.objects.filter(pk=request.user.pk)
            elif related._meta.model_name in {"snapshot", "folder", "crawl", "crawlschedule", "persona"}:
                rows = kwargs.get("queryset", related.objects.all())
                if related._meta.model_name == "persona" and not cast(User, request.user).has_perm("personas.view_persona"):
                    kwargs["queryset"] = rows.filter(permissions="public")
                else:
                    # Parent and folder choices change inherited access. An
                    # ArchiveResult also writes through to its parent Snapshot.
                    writes_parent = related is Folder or (related is Snapshot and self.opts.model_name == "archiveresult")
                    kwargs["queryset"] = scoped_records(request.user, rows, "change" if writes_parent else "view")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if not cast(User, request.user).is_superuser:
            if change and not self.has_change_permission(request, obj):
                raise PermissionDenied
            if not change:
                if hasattr(obj, "created_by_id"):
                    obj.created_by = request.user
                if (
                    getattr(obj, "folder_id", None)
                    and not scoped_records(request.user, Folder.objects.all(), "change").filter(pk=obj.folder_id).exists()
                ):
                    raise PermissionDenied
        super().save_model(request, obj, form, change)


class PermissionsAdminMixin(ScopedAdminMixin):
    permission_choices = PERMISSIONS_CHOICES

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        # Changing the parent or publication settings also changes the audience.
        if isinstance(obj, (Folder, Snapshot)) and not can_manage_sharing(obj, request.user):
            return (*fields, "parent", "permissions") if isinstance(obj, Folder) else (*fields, "folder", "permissions", "config", "crawl")
        return fields

    def get_urls(self):
        return [
            path(
                "<path:object_id>/set-permissions/",
                self.admin_site.admin_view(self.set_permissions_view),
                name=f"{self.opts.app_label}_{self.opts.model_name}_set_permissions",
            ),
            *super().get_urls(),
        ]

    def set_permissions_view(self, request, object_id):
        # Crawls use the same visibility picker, but retain their own propagation and ownership rules.
        crawl = self.opts.model_name == "crawl"
        methods = ["GET", "POST"]
        if request.method not in methods:
            return HttpResponseNotAllowed(methods)
        record = get_object_or_404(self.model, pk=object_id)
        if not can_manage_sharing(record, request.user) or not self.has_change_permission(request, record):
            raise PermissionDenied
        if request.method == "GET":
            return self.sharing_controls(request, record)
        if "share_action" in request.POST:
            return self.save_share(request, record)
        if not crawl and "permissions" not in request.POST:
            return self.edit_sharing(request, record)

        return self.set_visibility(request, record)

    def set_bulk_visibility(self, request, queryset, update):
        from archivebox.core.share_review import crawl_snapshots, review_share
        from archivebox.core.permissions import personal_snapshots

        permissions = request.POST.get("permissions", "").strip().lower()
        if permissions not in dict(self.permission_choices):
            messages.error(request, "Choose a valid permissions value.")
            return
        crawl = self.opts.model_name == "crawl"
        if not request.user.is_superuser:
            queryset = queryset.filter(created_by=request.user) if crawl else queryset.filter(personal_snapshots(request.user))
        if "share_action" in request.POST:
            # Strip admin annotations and ordering before grouping. In particular
            # tag joins must not count the same selected snapshot more than once.
            snapshots = crawl_snapshots(queryset) if crawl else Snapshot.objects.filter(pk__in=queryset.order_by().values("pk"))
            if review := review_share(request, scoped_records(request.user, snapshots), permissions):
                return review
        updated = update(queryset, permissions)
        messages.success(request, f"Set permissions to {permissions} on {updated} {self.opts.model_name}(s).")
        if "share_action" in request.POST:
            return JsonResponse({"redirect": request.get_full_path()})

    def set_visibility(self, request, record):
        crawl = self.opts.model_name == "crawl"
        permissions = request.POST.get("permissions", "").strip().lower()
        if permissions not in dict(self.permission_choices):
            return HttpResponseBadRequest("Invalid permissions value")
        if crawl:
            getattr(self, "update_crawl_permissions")(self.model.objects.filter(pk=record.pk), permissions)
        elif isinstance(record, Snapshot):
            record.config = {**record.config, "PERMISSIONS": permissions}
            record.ensure_permissions_config()
            if not record.safe_update({"config": record.config, "modified_at": timezone.now()}, refresh=False):
                return JsonResponse({"error": "Reload to see the latest changes."}, status=409)
            permissions = record.config["PERMISSIONS"]
        else:
            record.permissions = permissions
            record.save(update_fields=["permissions"])
        icon, label, fg, bg = PERMISSIONS_META[permissions]
        result = {"permissions": permissions, "icon": icon, "label": label, "fg": fg, "bg": bg}
        # A later return to private must never revive old invitations.
        if not crawl and permissions != "private":
            self.invitations(record).delete()
        result["url"] = self.share_url(request, record, permissions)
        return JsonResponse(result)

    def share_url(self, request, record, permissions):
        if self.opts.model_name == "crawl":
            return reverse("admin:core_snapshot_changelist", query={"crawl": record.pk})
        if permissions == "private":
            if isinstance(record, Snapshot):
                return None
            return build_admin_url(reverse("shared-folder", args=[record.pk]), request=request)
        if isinstance(record, Snapshot):
            return build_snapshot_detail_url(record, request=request)
        return build_web_url(f"/public/?folder={record.pk}", request=request)

    def invitations(self, record):
        return ShareInvitation.objects.filter(**{str(self.opts.model_name): record})

    def email_share(self, request, record):
        # Use the same machine configuration as the open page. Never send a
        # private invitation through the console fallback when SMTP is absent.
        config = request.archivebox_config
        if not config.EMAIL_HOST:
            raise PermissionDenied
        try:
            email = forms.EmailField(max_length=254).clean(request.POST["email"])
        except forms.ValidationError:
            return HttpResponseBadRequest("Invalid email")
        invitation = None
        if record.permissions != "private":
            url = self.share_url(request, record, record.permissions)
        else:
            invitation = ShareInvitation.objects.create(email=email, created_by=request.user, **{str(self.opts.model_name): record})
            token = signing.dumps(invitation.pk, salt="archivebox.share")
            url = build_admin_url(reverse("accept-share", args=[token]), request=request)
        # SMTP can take seconds. Keep network I/O outside database transactions.
        try:
            from archivebox.auth.mail import EmailBackend
            from archivebox.core.share_email import share_message

            message = share_message(request, record, email, url)
            if not EmailBackend(alias="default").send_messages([message], config=config):
                raise SMTPException
        except (SMTPException, OSError):
            if invitation:
                invitation.delete()
            return JsonResponse({"error": "Could not send email."}, status=502)
        if invitation:
            # A failed resend must leave the last delivered link usable.
            self.invitations(record).filter(email__iexact=email, pk__lt=invitation.pk).delete()
        return self.sharing_controls(request, record, sent=True, invitation=invitation.pk if invitation else None)

    def sharing_context(self, request, record, *, owner=None, grants=None):
        # Only the open popup needs the user list. Never resolve smart-folder matches here.
        crawl = self.opts.model_name == "crawl"
        current_owner = self.sharing_owner_id(record)
        owner = owner if owner is not None else current_owner
        parent = record.parent if isinstance(record, Folder) else record.folder
        inherited = {}
        if parent:
            # Strongest grant wins, with the nearest ancestor breaking ties.
            chain = Folder.ancestor_map([parent])
            sources = Folder.objects.only("name", "owner", "created_by").prefetch_related("editors", "shared_with").in_bulk(chain)
            for pk in reversed(chain):
                if not (source := sources.get(pk)):
                    continue
                manage = can_manage_sharing(source, request.user)
                url = reverse("admin:core_folder_set_permissions", args=[pk]) if manage else ""
                editors = {sharing_owner(source), *(u.pk for u in source.editors.all())}
                for uid in editors.union(u.pk for u in source.shared_with.all()):
                    if uid in editors or uid not in inherited or not inherited[uid]["write"]:
                        inherited[uid] = {"write": uid in editors, "name": source.name if manage else "", "url": url}

        # Crawl access follows its folder. Never fan out grants to individual captures.
        readers = set() if crawl else set(record.shared_with.values_list("pk", flat=True))
        editors = set() if crawl else set(record.editors.values_list("pk", flat=True))
        # Preview the draft before resolving inherited roles. In particular a
        # former owner can still be an editor through a parent folder.
        for uid, access in (grants or {}).items():
            readers.discard(uid)
            editors.discard(uid)
            if access == "read":
                readers.add(uid)
            elif access == "write":
                editors.add(uid)
        # Keep a deactivated owner visible, without offering them to other records.
        users = get_user_model().objects.filter(Q(is_active=True) | Q(pk=current_owner))
        if crawl:
            users = users.filter(pk__in=[owner, *inherited])
        users = list(users.order_by("username").values("id", "username", "is_staff"))
        people, available = [], []
        for user in users:
            uid = user["id"]
            if uid == owner:
                continue
            source = inherited.get(uid)
            direct = uid in readers or uid in editors
            if not direct and not source:
                available.append(user)
                continue
            write = user["is_staff"] and (uid in editors or source and source["write"])
            # Removing a direct grant must never demote the inherited role.
            options = {}
            if not write or not source or not source["write"]:
                options["read"] = "Viewer"
            if user["is_staff"]:
                options["write"] = "Editor"
            if direct and not (source and not source["write"] and write):
                options["remove"] = "Remove direct access" if source else "Remove"
            people.append(dict(user, source=source, options=options, access="write" if write else "read"))

        smtp = not crawl and bool(request.archivebox_config.EMAIL_HOST)
        invitations = self.invitations(record).values("id", "email") if smtp else []
        context = dict(users=users, owner=owner, people=people, available=available, smtp=smtp, invitations=invitations)
        context["new_recipient"] = {"options": {"read": "Viewer", "write": "Editor", "remove": "Remove"}}
        if crawl:
            context.update(crawl=record, can_transfer=request.user.is_superuser)
            if parent and can_manage_sharing(parent, request.user):
                context["share_folder"] = parent
        return context

    def sharing_controls(self, request, record, **result):
        from archivebox.core.templatetags.core_tags import folder_display_name

        context = self.sharing_context(request, record)
        folder = record if isinstance(record, Folder) else None
        if context.get("crawl"):
            result["crawl"] = True
        result.update(
            html=render_to_string("admin/share.html#people", context),
            owner=str(context["owner"]),
            permissions=normalize_permissions(record.permissions),
        )
        icon, label, _, _ = PERMISSIONS_META[result["permissions"]]
        result.update(icon=icon, label=label)
        result["url"] = self.share_url(request, record, record.permissions)
        if folder:
            result["folder"] = {
                "name": folder_display_name(folder.name)[1] or folder.name,
                "is_smart": folder.is_smart,
                "is_container": folder.is_container,
                "url": reverse("admin:core_snapshot_changelist", query={"folder": folder.pk}),
            }
        return JsonResponse(result)

    def sharing_owner_id(self, record):
        if owner := sharing_owner(record):
            return owner
        # Seeded folders and deleted creators have no attribution. Never create accounts on GET.
        admins = (
            get_user_model().objects.filter(is_active=True, is_staff=True, is_superuser=True).order_by("pk").values_list("pk", flat=True)
        )
        return admins.filter(username="system").first() or admins.first()

    def save_share(self, request, record):
        from archivebox.core.share_review import crawl_snapshots, review_share

        post = request.POST
        crawl = self.opts.model_name == "crawl"
        visibility = post.get("permissions", record.permissions)
        grants = {int(k[7:]): v for k, v in post.items() if k.startswith("access_") and k[7:].isdecimal() and len(k) <= 25}
        if visibility not in dict(self.permission_choices) or (crawl and (grants or "owner" in post or "email" in post)):
            return HttpResponseBadRequest("Invalid sharing settings")
        if "owner" in post and (not post["owner"].isdecimal() or len(post["owner"]) > 18 or "email" in post):
            return HttpResponseBadRequest("Invalid owner")
        owner = int(post["owner"]) if "owner" in post else None
        context = self.sharing_context(request, record, owner=owner, grants=grants)
        users = {u["id"]: u for u in context["users"]}
        if "owner" in post and not users.get(owner, {}).get("is_staff"):
            return HttpResponseBadRequest("Invalid owner")
        owner = context["owner"]
        audience = [(p["id"], p["username"], p["options"][p["access"]]) for p in context["people"]]
        # Keep pending changes visible above the scroll in a long list of existing viewers.
        audience.sort(key=lambda person: person[0] not in grants)
        revoked = post.getlist("cancel_invitation")
        if any(not pk.isdecimal() or len(pk) > 18 for pk in revoked):
            return HttpResponseBadRequest("Invalid invitation")
        if visibility == "private" and "owner" not in post and not crawl:
            audience.extend(
                (None, i["email"], "Viewer") for i in self.invitations(record).values("email", "id") if str(i["id"]) not in revoked
            )
        if "email" in post:
            if not context["smtp"]:
                raise PermissionDenied
            try:
                forms.EmailField(max_length=254).clean(post["email"])
            except forms.ValidationError:
                return HttpResponseBadRequest("Invalid email")
            audience.insert(0, (None, post["email"], "Viewer"))
        if owner in users:
            if "owner" in post:
                audience.insert(0, (owner, users[owner]["username"], "New owner"))
            else:
                audience.append((owner, users[owner]["username"], "Owner"))

        if crawl:
            snapshots = crawl_snapshots(self.model.objects.filter(pk=record.pk))
        elif isinstance(record, Folder):
            # A smart folder grants access to its saved filter, never to
            # arbitrary matches. Only actual folder membership is inherited.
            folders = folder_descendants({record.pk}) if record.is_container else [record.pk]
            snapshots = Snapshot.objects.filter(folder_id__in=folders)
        else:
            snapshots = Snapshot.objects.filter(pk=record.pk)
        if review := review_share(request, scoped_records(request.user, snapshots), visibility, audience):
            return review
        if crawl:
            return self.set_visibility(request, record)

        # Apply the draft together. A failed grant or concurrent transfer
        # must not leave the visibility or other recipients half changed.
        with transaction.atomic():
            if "permissions" in post:
                response = self.set_visibility(request, record)
                if response.status_code != 200:
                    return response
                record.refresh_from_db()
            grants.pop(owner, None)
            if grants and (error := self.set_recipients(request, record, grants)):
                transaction.set_rollback(True)
                return error
            if revoked:
                self.invitations(record).filter(pk__in=revoked).delete()
            if "owner" in post:
                response = self.set_owner(request, record, owner)
                if response.status_code != 200:
                    transaction.set_rollback(True)
                return response
        if "email" in post:
            return self.email_share(request, record)
        return self.sharing_controls(request, record)

    def edit_sharing(self, request, record):
        if "email" in request.POST:
            return self.email_share(request, record)
        if "cancel_invitation" in request.POST:
            try:
                pk = forms.IntegerField(min_value=1, max_value=2**63 - 1).clean(request.POST["cancel_invitation"])
            except forms.ValidationError:
                return HttpResponseBadRequest("Invalid invitation")
            self.invitations(record).filter(pk=pk).delete()
            return self.sharing_controls(request, record, cancelled=True)
        target = request.POST.get("owner", request.POST.get("recipient", ""))
        if not target.isdecimal() or len(target) > 18:
            return HttpResponseBadRequest("Invalid user")
        pk = int(target)
        if "recipient" in request.POST:
            access = request.POST.get("access")
            if error := self.set_recipients(request, record, {pk: access}):
                return error
            return self.sharing_controls(request, record, access=access)
        return self.set_owner(request, record, pk)

    def set_owner(self, request, record, pk):
        if not get_user_model().objects.filter(pk=pk, is_active=True, is_staff=True).exists():
            return HttpResponseBadRequest("Invalid owner")
        # A concurrent transfer must invalidate this operation.
        rows = self.model.objects.filter(pk=record.pk, owner_id=record.owner_id)
        creator_id = record.crawl.created_by_id if isinstance(record, Snapshot) else record.created_by_id
        changes: dict[str, object] = {"owner_id": pk if pk != creator_id else None}
        if isinstance(record, Snapshot):
            rows = rows.filter(crawl__created_by_id=creator_id, modified_at=record.modified_at)
            changes["modified_at"] = timezone.now()
        else:
            rows = rows.filter(created_by_id=creator_id)
        if not rows.update(**changes):
            return JsonResponse({"error": "Reload to see the latest changes."}, status=409)
        self.invitations(record).delete()
        self.log_change(request, record, f"Changed owner to {pk}.")
        return JsonResponse({"owner": str(pk)})

    def set_recipients(self, request, record, grants):
        if self.sharing_owner_id(record) in grants or not set(grants.values()) <= {"read", "write", "remove"}:
            return HttpResponseBadRequest("Invalid access")
        readers = {pk for pk, access in grants.items() if access == "read"}
        editors = {pk for pk, access in grants.items() if access == "write"}
        users = get_user_model().objects.filter(is_active=True).filter(Q(pk__in=readers) | Q(pk__in=editors, is_staff=True))
        if set(users.values_list("pk", flat=True)) != readers | editors:
            return HttpResponseBadRequest("Invalid recipient")
        # Apply only the submitted changes. Replacing the whole relation
        # could erase another editor's grants made while the popup was open.
        with transaction.atomic():
            for allowed, relation in ((readers, record.shared_with), (editors, record.editors)):
                relation.remove(*(grants.keys() - allowed))
                relation.add(*allowed)
            self.log_change(request, record, ", ".join(f"User {pk}: {access}" for pk, access in grants.items()))

    def snapshot_permissions_choices(self):
        return [(value, label, PERMISSIONS_META[value][0]) for value, label in self.permission_choices]

    @admin.display(
        description=format_html('<span role="img" title="Visibility" aria-label="Visibility">{}</span>', render_permission_icon("private")),
        ordering="permissions",
    )
    def permissions_badge(self, obj):
        permissions = obj.__dict__.get("snapshot_permissions")
        if permissions is None:
            permissions = obj.permissions
        permissions = normalize_permissions(permissions)
        icon, label, _, _ = PERMISSIONS_META[permissions]
        if getattr(obj, "sharing_readonly", False):
            return format_html('<span class="snapshot-permissions-icon" title="{}">{}</span>', label, icon)
        return format_html(
            '<span class="snapshot-permissions-quick" data-current-permissions="{}" data-permissions-url="{}">'
            '<button type="button" class="snapshot-permissions-button snapshot-permissions-{}" title="{}" aria-label="Change {} permissions: {}" aria-haspopup="menu" aria-expanded="false">'
            '<span class="snapshot-permissions-icon" aria-hidden="true">{}</span>'
            "</button></span>",
            permissions,
            reverse(f"{self.admin_site.name}:{self.opts.app_label}_{self.opts.model_name}_set_permissions", args=[obj.pk]),
            permissions,
            label,
            self.opts.model_name,
            label,
            icon,
        )
