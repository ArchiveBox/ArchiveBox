from __future__ import annotations

from typing import cast, TYPE_CHECKING
from functools import wraps
from django.core.exceptions import PermissionDenied
from django.views.decorators.cache import never_cache
from django.db import connections
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.expressions import RawSQL
from django.http import HttpRequest
from django.utils.html import format_html

if TYPE_CHECKING:
    from django.contrib.auth.models import User


PERMISSIONS_PUBLIC = "public"
PERMISSIONS_UNLISTED = "unlisted"
PERMISSIONS_PRIVATE = "private"
PERMISSIONS_CHOICES = (
    (PERMISSIONS_PUBLIC, "Public"),
    (PERMISSIONS_UNLISTED, "Unlisted"),
    (PERMISSIONS_PRIVATE, "Private"),
)
PERMISSIONS_VALUES = {value for value, _label in PERMISSIONS_CHOICES}


def render_permission_icon(permissions):
    permission_path = {
        "public": "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h18M12 3c4 5 4 13 0 18-4-5-4-13 0-18Z",
        "unlisted": "M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75",
        "private": "M5 10h14v11H5ZM8 10V7a4 4 0 0 1 8 0v3m-4 4v3",
    }[permissions]
    return format_html(
        '<svg viewBox="0 0 24 24" width="1em" height="1em" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{}"/></svg>',
        permission_path,
    )


PERMISSIONS_META = {
    PERMISSIONS_PUBLIC: (
        render_permission_icon(PERMISSIONS_PUBLIC),
        "Public",
        "light-dark(#047857, #81d7aa)",
        "light-dark(#d1fae5, #203e34)",
    ),
    PERMISSIONS_UNLISTED: (
        render_permission_icon(PERMISSIONS_UNLISTED),
        "Unlisted",
        "light-dark(#1d4ed8, var(--blue))",
        "light-dark(#dbeafe, var(--selected))",
    ),
    PERMISSIONS_PRIVATE: (
        render_permission_icon(PERMISSIONS_PRIVATE),
        "Private",
        "light-dark(#991b1b, #ff9996)",
        "light-dark(#fee2e2, #48282e)",
    ),
}


def permits_snapshot_link(source: str, target: str) -> bool:
    """A stored link must never make its target available to a wider audience."""
    allowed = {
        PERMISSIONS_PUBLIC: {PERMISSIONS_PUBLIC},
        PERMISSIONS_UNLISTED: {PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED},
        PERMISSIONS_PRIVATE: PERMISSIONS_VALUES,
    }
    return target in allowed.get(source, ())


def normalize_permissions(permissions: object, *, default: str = PERMISSIONS_PRIVATE) -> str:
    permissions = str(permissions or "").strip().lower()
    if permissions not in PERMISSIONS_VALUES:
        return default
    return permissions


def is_admin_user(request: HttpRequest) -> bool:
    user = request.user
    return bool(user.is_authenticated and user.is_active and cast("User", user).is_staff)


def is_superuser(request: HttpRequest) -> bool:
    # Anonymous users and custom auth backends may lack the permissions mixin.
    return bool(getattr(request.user, "is_superuser", False))


def require_superuser(request):
    """Collection-wide settings, machine telemetry and raw storage require full access."""
    if not is_admin_user(request) or not is_superuser(request):
        raise PermissionDenied


def superuser_required(view):
    from django.contrib.auth.views import redirect_to_login

    @wraps(view)
    @never_cache
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), login_url="/admin/login/")
        require_superuser(request)
        return view(request, *args, **kwargs)

    return wrapped


def sharing_owner(record):
    if record._meta.model_name == "crawl":
        return record.created_by_id
    return record.owner_id or (record.crawl.created_by_id if record._meta.model_name == "snapshot" else record.created_by_id)


def can_manage_sharing(record, user):
    if not user.is_active or not user.is_staff:
        return False
    return user.is_superuser or (
        sharing_owner(record) == user.pk and user.has_perm(f"{record._meta.app_label}.change_{record._meta.model_name}")
    )


def personal_snapshots(user):
    """Match the effective owner, including username matches from search."""
    from archivebox.crawls.models import Crawl

    # Keep ownership inside the visibility predicate. A join under the OR
    # can compare every recent snapshot with every crawl before LIMIT applies.
    ids = user.order_by().values("pk") if isinstance(user, QuerySet) else [user.pk]
    owned = Crawl.objects.filter(created_by_id__in=ids).order_by().values("pk")
    return Q(owner_id__in=ids) | Q(owner__isnull=True, crawl_id__in=owned)


def _grants(model, user, write):
    # Subqueries avoid duplicate rows when a grant overlaps folder access.
    field = f"{model._meta.model_name}_id"
    grants = Q(pk__in=model.editors.through.objects.filter(user_id=user.pk).values(field))
    if not write:
        grants |= Q(pk__in=model.shared_with.through.objects.filter(user_id=user.pk).values(field))
    return grants


def accessible_folders(user, *, write=False, folder_id=None):
    from archivebox.core.models import Folder

    if not user.is_active or (write and not user.is_staff):
        return Folder.objects.none().values_list("pk", flat=True)
    # Only stored membership conveys access, never smart-folder matches.
    roots = _grants(Folder, user, write)
    if user.is_staff:
        roots |= Q(owner=user) | Q(owner__isnull=True, created_by=user)
    # Keep inherited access inside the calling query. Loading every parent
    # in Python made even a single file read scale with the entire collection.
    # UNION visits overlapping grants once and terminates on cyclic legacy data.
    granted = Folder.objects.filter(roots).order_by().values("pk")
    db = connections[granted.db]
    table = db.ops.quote_name(Folder._meta.db_table)
    sql, params = granted.query.get_compiler(using=granted.db).as_sql()
    if folder_id is None:
        sql = f"""WITH RECURSIVE granted(id) AS (
            {sql}
            UNION
            SELECT f.id FROM {table} f JOIN granted g ON f.parent_id = g.id
        ) SELECT id FROM granted"""
    else:
        # A single static asset only needs its ancestor chain, even if a
        # grant covers thousands of siblings. Return the starting folder ID
        # so the outer query still checks the snapshot's current membership.
        sql = f"""WITH RECURSIVE branch(origin, id, parent_id) AS (
            SELECT id, id, parent_id FROM {table} WHERE id = %s
            UNION
            SELECT b.origin, f.id, f.parent_id FROM {table} f JOIN branch b ON f.id = b.parent_id
        ) SELECT origin FROM branch WHERE id IN ({sql})"""
        params = (Folder._meta.pk.get_db_prep_value(folder_id, db), *params)
    ids = RawSQL(sql, params, output_field=Folder._meta.pk)
    return Folder.objects.filter(pk__in=ids).order_by().values_list("pk", flat=True)


def folder_descendants(allowed):
    from archivebox.core.models import Folder

    if allowed:
        children = {}
        for pk, parent in Folder.objects.exclude(parent=None).order_by().values_list("pk", "parent_id"):
            children.setdefault(parent, []).append(pk)
        pending = list(allowed)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in allowed:
                    allowed.add(child)
                    pending.append(child)
    return allowed


def snapshot_access(user, *, write=False, snapshot=None) -> Q:
    from archivebox.core.models import Snapshot

    if not user.is_active or (write and not user.is_staff):
        return Q(pk__in=[])
    access = _grants(Snapshot, user, write)
    if user.is_staff:
        access |= personal_snapshots(user)
    if snapshot is not None and snapshot.folder_id is None:
        return access
    return access | Q(folder_id__in=accessible_folders(user, write=write, folder_id=snapshot.folder_id if snapshot is not None else None))


def scoped_records(user, queryset, action="view", *, direct=False):
    """Django checks the model permission. Limit admin lists, choices and actions to authorized rows."""
    if not user.is_active:
        return queryset.none()
    model = queryset.model._meta.model_name
    write = action != "view"
    if direct and not write:
        # Local CLI selections can include everything accessible by direct
        # reference, even for readers without Django admin access.
        if model == "snapshot":
            return queryset.filter(visible_snapshots(user, direct=True))
        if model == "crawl":
            access = Q(permissions__in=[PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED]) | Q(created_by=user)
            if user.is_staff and user.has_perm("crawls.view_crawl"):
                access |= Q(folder_id__in=accessible_folders(user))
            return queryset.filter(access)
    if not user.is_staff:
        return queryset.none()
    if user.is_superuser:
        return queryset
    if model == "tag" and not write:
        from archivebox.core.models import Snapshot

        # Retain the creator's own unused names. Other tags become visible
        # through an assignment, so a revoked share removes its suggestions.
        access = Q(created_by=user)
        assignments = scoped_records(user, Snapshot.objects.filter(tags=OuterRef("pk")), direct=direct)
        return queryset.filter(access | Q(Exists(assignments)))
    if model == "archiveresult":
        from archivebox.core.models import Snapshot

        access = visible_snapshots(user, direct=True) if direct and not write else snapshot_access(user, write=write)
        return queryset.filter(snapshot_id__in=Snapshot.objects.filter(access))
    if model == "snapshot":
        access = snapshot_access(user, write=write)
    elif model == "folder":
        access = Q(pk__in=accessible_folders(user, write=write))
    elif model in {"tag", "persona", "crawl", "crawlschedule"}:
        access = Q(created_by=user)
        if model in {"crawl", "crawlschedule"}:
            folder = "folder_id" if model == "crawl" else "template__folder_id"
            access |= Q(**{f"{folder}__in": accessible_folders(user, write=write)})
    else:
        # A creator field alone does not establish ownership for a new model.
        return queryset.none()
    if not write and model in {"snapshot", "folder", "persona"}:
        access |= Q(permissions=PERMISSIONS_PUBLIC)
    return queryset.filter(access)


def can_read_private_snapshot(user, snapshot) -> bool:
    if not user.is_active:
        return False
    return (user.is_staff and user.is_superuser) or type(snapshot).objects.filter(
        snapshot_access(user, snapshot=snapshot),
        pk=snapshot.pk,
    ).exists()


def can_view_snapshots(request: HttpRequest) -> bool:
    """Use the list's own entry check before offering an admin viewer."""
    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.models import Snapshot

    return archivebox_admin.has_permission(request) and archivebox_admin.get_model_admin(Snapshot).has_view_or_change_permission(request)


def can_add_crawl(request: HttpRequest) -> bool:
    return is_admin_user(request) and cast("User", request.user).has_perm("crawls.add_crawl")


def get_snapshot_permissions(snapshot) -> str:
    return normalize_permissions(snapshot.permissions)


def can_view_snapshot(request: HttpRequest, snapshot) -> bool:
    permissions = get_snapshot_permissions(snapshot)
    unlisted_ok = permissions == PERMISSIONS_UNLISTED and not getattr(snapshot, "matched_by_prefix", False)
    return permissions == PERMISSIONS_PUBLIC or unlisted_ok or can_read_private_snapshot(request.user, snapshot)


def can_view_crawl(request: HttpRequest, crawl, *, direct: bool) -> bool:
    permissions = normalize_permissions(crawl.permissions)
    if permissions == PERMISSIONS_PUBLIC or (direct and permissions == PERMISSIONS_UNLISTED):
        return True
    user = cast("User", request.user)
    if not user.is_authenticated or not user.is_active:
        return False
    if user.pk == crawl.created_by_id or (user.is_staff and user.is_superuser):
        return True
    # File and plugin requests use the same live folder grants as the admin.
    # An unrelated staff account has no implicit access to a private crawl.
    if not crawl.folder_id or not user.has_perm("crawls.view_crawl"):
        return False
    return scoped_records(user, type(crawl).objects.filter(pk=crawl.pk)).exists()


def public_snapshots_queryset(queryset: QuerySet) -> QuerySet:
    return queryset.filter(permissions=PERMISSIONS_PUBLIC).exclude(status=queryset.model.DELETING_STATE)


def discoverable_snapshots_queryset(request: HttpRequest | None, queryset: QuerySet, *, direct=False) -> QuerySet:
    # Storage cleanup can take several passes. Stop listing a snapshot as
    # soon as deletion is queued, including when a share still grants access.
    if not direct:
        queryset = queryset.exclude(status=queryset.model.DELETING_STATE)
    # Only a complete, direct reference includes unlisted captures. Local exports have no request.
    if request is None or (is_admin_user(request) and cast("User", request.user).is_superuser):
        return queryset
    return queryset.filter(visible_snapshots(request.user, direct=direct))


def visible_snapshots(user, *, direct=False):
    visible = Q(permissions__in=[PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED]) if direct else Q(permissions=PERMISSIONS_PUBLIC)
    if user.is_active:
        visible |= snapshot_access(user)
    return visible
