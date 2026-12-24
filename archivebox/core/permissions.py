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


def personal_snapshots(user):
    return Q(owner=user) | Q(owner__isnull=True, crawl__created_by=user)


def accessible_folders(user, *, write=False):
    from archivebox.core.models import Folder

    if not user.is_active or (write and not user.is_staff):
        return set()
    # Resolve grants against folder metadata only. Smart-folder matches never
    # convey access, and a move or revocation takes effect on the next request.
    roots = Q(pk__in=Folder.editors.through.objects.filter(user_id=user.pk).values("folder_id"))
    if not write:
        roots |= Q(pk__in=Folder.shared_with.through.objects.filter(user_id=user.pk).values("folder_id"))
    if user.is_staff:
        roots |= Q(owner=user) | Q(owner__isnull=True, created_by=user)
    allowed = set(Folder.objects.filter(roots).order_by().values_list("pk", flat=True))
    return folder_descendants(allowed)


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


def snapshot_access(user, *, write=False) -> Q:
    from archivebox.core.models import Snapshot

    if not user.is_active or (write and not user.is_staff):
        return Q(pk__in=[])
    # Subqueries avoid duplicates when both the folder and the Snapshot are shared.
    access = Q(pk__in=Snapshot.editors.through.objects.filter(user_id=user.pk).values("snapshot_id"))
    if not write:
        access |= Q(pk__in=Snapshot.shared_with.through.objects.filter(user_id=user.pk).values("snapshot_id"))
    if user.is_staff:
        access |= personal_snapshots(user)
    return access | Q(folder_id__in=accessible_folders(user, write=write))


def scoped_records(user, queryset, action="view"):
    """Django checks the model permission. Limit admin lists, choices and actions to authorized rows."""
    if not (user.is_active and user.is_staff):
        return queryset.none()
    if user.is_superuser:
        return queryset
    model = queryset.model._meta.model_name
    write = action != "view"
    if model in {"snapshot", "archiveresult"}:
        access = snapshot_access(user, write=write)
        if model == "archiveresult":
            from archivebox.core.models import Snapshot

            return queryset.filter(snapshot_id__in=Snapshot.objects.filter(access).values("pk"))
        if not write:
            access |= Q(permissions=PERMISSIONS_PUBLIC)
    elif model == "folder":
        access = Q(pk__in=accessible_folders(user, write=write))
        if not write:
            access |= Q(permissions=PERMISSIONS_PUBLIC)
    elif model in {"crawl", "crawlschedule"}:
        folder = "folder_id" if model == "crawl" else "template__folder_id"
        access = Q(created_by=user) | Q(**{f"{folder}__in": accessible_folders(user, write=write)})
    else:
        access = Q(created_by=user)
        if model == "persona" and not write:
            access |= Q(permissions=PERMISSIONS_PUBLIC)
    return queryset.filter(access)


def can_read_private_snapshot(user, snapshot) -> bool:
    if not user.is_active:
        return False
    return (user.is_staff and user.is_superuser) or type(snapshot).objects.filter(snapshot_access(user), pk=snapshot.pk).exists()


def can_add_crawl(request: HttpRequest) -> bool:
    return is_admin_user(request) and request.user.has_perm("crawls.add_crawl")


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
    if request is None or (is_admin_user(request) and request.user.is_superuser):
        return queryset
    if request.user.is_active:
        return queryset.filter(Q(permissions=PERMISSIONS_PUBLIC) | snapshot_access(request.user))
    return public_snapshots_queryset(queryset)


def direct_snapshots_queryset(request: HttpRequest, queryset: QuerySet) -> QuerySet:
    if is_admin_user(request) and request.user.is_superuser:
        return queryset
    if request.user.is_active:
        return queryset.filter(Q(permissions__in=[PERMISSIONS_PUBLIC, PERMISSIONS_UNLISTED]) | snapshot_access(request.user))
    return filter_snapshots_by_permissions(queryset, direct=True)
