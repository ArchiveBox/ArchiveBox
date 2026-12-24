from __future__ import annotations

from django.db.models import Q, QuerySet
from django.http import HttpRequest
from django.utils.html import format_html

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
    PERMISSIONS_PUBLIC: (render_permission_icon(PERMISSIONS_PUBLIC), "Public", "#047857", "#d1fae5"),
    PERMISSIONS_UNLISTED: (render_permission_icon(PERMISSIONS_UNLISTED), "Unlisted", "#1d4ed8", "#dbeafe"),
    PERMISSIONS_PRIVATE: (render_permission_icon(PERMISSIONS_PRIVATE), "Private", "#991b1b", "#fee2e2"),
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
    return bool(user.is_authenticated and user.is_active and user.is_staff)


def can_read_snapshots(user) -> bool:
    return user.is_active and user.has_perm("core.view_snapshot")


def organization_ids(user, permission, *, app_label="core"):
    from archivebox.core.models import Organization, OrganizationMembership

    grants = OrganizationMembership.objects.filter(
        user=user,
        permissions__content_type__app_label=app_label,
        permissions__codename=permission,
    )
    if not user.is_active:
        return Organization.objects.none().values_list("pk", flat=True)
    access = Q(pk__in=grants.values("organization_id"))
    if user.is_staff:
        access |= Q(owner=user)
    return Organization.objects.filter(access).values_list("pk", flat=True)


def personal_snapshots(user):
    # A transfer changes access without relabeling the original capture or
    # moving its files. Restricted API keys remain personal after transfers.
    return Q(organization__isnull=True) & (Q(owner=user) | Q(owner__isnull=True, crawl__created_by=user))


def snapshot_access(user, permission="view_snapshot") -> Q:
    from archivebox.core.models import Snapshot

    if not user.is_active:
        return Q(pk__in=[])
    access = Q(organization_id__in=organization_ids(user, permission))
    if permission != "view_snapshot":
        access &= Q(organization_id__in=organization_ids(user, "view_snapshot"))
    if not (can_read_snapshots(user) and user.has_perm(f"core.{permission}")):
        return access
    access |= personal_snapshots(user)
    if permission != "view_snapshot":
        return access
    # Shares are read-only. Subqueries keep overlapping grants from
    # duplicating the same Snapshot in counts or on consecutive pages.
    direct = Snapshot.shared_with.through.objects.filter(user_id=user.pk)
    groups = Snapshot.shared_with_groups.through.objects.filter(group_id__in=user.groups.values("pk"))
    return access | Q(pk__in=direct.values("snapshot_id")) | Q(pk__in=groups.values("snapshot_id"))


def scoped_records(user, queryset, action="view"):
    """Scope Django admin rows after the model permission check."""
    if user.is_active and user.is_superuser:
        return queryset
    if not user.is_active:
        return queryset.none()
    opts = queryset.model._meta
    model = opts.model_name
    if model == "snapshot":
        access = snapshot_access(user, f"{action}_snapshot")
        if action == "view":
            access |= Q(permissions=PERMISSIONS_PUBLIC)
        return queryset.filter(access)

    # Related rows use their parent directly. This also makes revocation and
    # transfers effective without rewriting child rows or maintaining a cache.
    prefix = "snapshot__" if model == "archiveresult" else ""
    org = f"{prefix}organization_id"
    grants = organization_ids(user, f"{action}_{model}", app_label=opts.app_label)
    access = Q(**{f"{org}__in": grants})
    if action in {"change", "delete"}:
        view = organization_ids(user, f"view_{model}", app_label=opts.app_label)
        access &= Q(**{f"{org}__in": view})
    if model == "archiveresult":
        personal = Q(snapshot__owner=user) | Q(snapshot__owner__isnull=True, snapshot__crawl__created_by=user)
    elif model == "folder":
        personal = Q(owner=user) | Q(owner__isnull=True, created_by=user)
    else:
        personal = Q(created_by=user)
    if action == "view" and model in {"folder", "persona"}:
        access |= Q(permissions=PERMISSIONS_PUBLIC)
    return queryset.filter(access | (Q(**{f"{org}__isnull": True}) & personal))


def can_read_private_snapshot(user, snapshot) -> bool:
    if not user.is_active or user.is_superuser:
        return user.is_active and user.is_superuser
    return type(snapshot).objects.filter(snapshot_access(user), pk=snapshot.pk).exists()


def can_add_crawl(request: HttpRequest) -> bool:
    if request.user.is_authenticated:
        return request.user.has_perm("crawls.add_crawl")
    from archivebox.config.common import get_request_config

    return get_request_config(request).PUBLIC_ADD_VIEW


def get_snapshot_permissions(snapshot) -> str:
    return normalize_permissions(snapshot.permissions)


def can_view_snapshot(request: HttpRequest, snapshot) -> bool:
    permissions = get_snapshot_permissions(snapshot)
    unlisted_ok = permissions == PERMISSIONS_UNLISTED and not getattr(snapshot, "matched_by_prefix", False)
    return permissions == PERMISSIONS_PUBLIC or unlisted_ok or can_read_private_snapshot(request.user, snapshot)


def _persona_ids_for_permissions(allowed_permissions: set[str]) -> list[str]:
    from archivebox.personas.models import Persona

    return [str(persona_id) for persona_id in Persona.objects.filter(permissions__in=allowed_permissions).values_list("id", flat=True)]


def filter_personas_by_permissions(queryset: QuerySet, allowed_permissions: set[str]) -> QuerySet:
    return queryset.filter(id__in=_persona_ids_for_permissions(allowed_permissions))


def filter_snapshots_by_permissions(queryset: QuerySet, *, direct: bool = False, allowed_permissions: set[str] | None = None) -> QuerySet:
    allowed_permissions = allowed_permissions or ({PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED} if direct else {PERMISSIONS_PUBLIC})
    allowed = sorted(allowed_permissions)
    return queryset.filter(permissions__in=allowed)


def public_snapshots_queryset(queryset: QuerySet) -> QuerySet:
    return filter_snapshots_by_permissions(queryset, direct=False)


def discoverable_snapshots_queryset(request: HttpRequest | None, queryset: QuerySet) -> QuerySet:
    # Incomplete references and URL lookups must not reveal unlisted/private captures.
    # Local exports have no request and retain captures of every permission level.
    if request is None or (request.user.is_active and request.user.is_superuser):
        return queryset
    if request.user.is_active:
        return queryset.filter(Q(permissions=PERMISSIONS_PUBLIC) | snapshot_access(request.user))
    return public_snapshots_queryset(queryset)


def direct_snapshots_queryset(request: HttpRequest, queryset: QuerySet) -> QuerySet:
    if request.user.is_active and request.user.is_superuser:
        return queryset
    if request.user.is_active:
        return queryset.filter(Q(permissions__in=[PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED]) | snapshot_access(request.user))
    return filter_snapshots_by_permissions(queryset, direct=True)
