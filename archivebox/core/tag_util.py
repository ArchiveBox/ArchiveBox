from __future__ import annotations

from collections import defaultdict
from html import unescape
from typing import Any
from urllib.parse import unquote

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import CharField, Count, Exists, F, Func, IntegerField, OuterRef, Prefetch, QuerySet, Subquery, Value
from django.db.models.functions import Cast, Coalesce, Lower
from django.http import HttpRequest
from django.urls import reverse

from archivebox.config.common import get_config
from archivebox.core.models import ArchiveResult, Snapshot, SnapshotTag, Tag
from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_role_output_url
from archivebox.misc.util import sanitize_html_text
from archivebox.plugins.discovery import get_snapshot_role_names


TAG_SNAPSHOT_PREVIEW_LIMIT = 10
TAG_SORT_CHOICES = (
    ("name_asc", "Name A-Z"),
    ("name_desc", "Name Z-A"),
    ("created_desc", "Created newest"),
    ("created_asc", "Created oldest"),
    ("snapshots_desc", "Most snapshots"),
    ("snapshots_asc", "Fewest snapshots"),
)
TAG_HAS_SNAPSHOTS_CHOICES = (
    ("all", "All"),
    ("yes", "Has snapshots"),
    ("no", "No snapshots"),
)


def normalize_tag_name(name: str) -> str:
    return sanitize_html_text(name).strip()


def normalize_tag_sort(sort: str = "created_desc") -> str:
    valid_sorts = {key for key, _label in TAG_SORT_CHOICES}
    return sort if sort in valid_sorts else "created_desc"


def normalize_has_snapshots_filter(value: str = "all") -> str:
    valid_filters = {key for key, _label in TAG_HAS_SNAPSHOTS_CHOICES}
    return value if value in valid_filters else "all"


def normalize_created_by_filter(created_by: str = "") -> str:
    return created_by if str(created_by).isdigit() else ""


def normalize_created_year_filter(year: str = "") -> str:
    year = (year or "").strip()
    return year if len(year) == 4 and year.isdigit() else ""


class _TagAssignmentID(Func):
    output_field = IntegerField()

    def as_sql(self, compiler, connection, **extra_context):
        return compiler.compile(self.get_source_expressions()[0])

    def as_sqlite(self, compiler, connection, **extra_context):
        # Older collections retain text tag IDs in the through table.
        # A text RHS lets SQLite use its index with either column affinity.
        return compiler.compile(Cast(self.get_source_expressions()[0], output_field=CharField()))


def tag_assignments_matching(predicate):
    tag_ids = Tag.objects.filter(predicate).order_by().values_list(_TagAssignmentID("pk"), flat=True)
    return SnapshotTag.objects.filter(tag_id__in=tag_ids).order_by()


def _tag_snapshot_memberships():
    return SnapshotTag.objects.filter(tag_id=_TagAssignmentID(OuterRef("pk")))


def annotate_tag_snapshot_counts(queryset, snapshot_queryset=None):
    memberships = _tag_snapshot_memberships()
    if snapshot_queryset is not None:
        memberships = memberships.filter(snapshot_id__in=snapshot_queryset.order_by().values("pk"))
    counts = memberships.order_by().values("tag_id").annotate(count=Count("*")).values("count")
    return queryset.annotate(num_snapshots=Coalesce(Subquery(counts, output_field=IntegerField()), Value(0)))


def get_matching_tags(
    query: str = "",
    sort: str = "created_desc",
    created_by: str = "",
    year: str = "",
    has_snapshots: str = "all",
) -> QuerySet[Tag]:
    sort = normalize_tag_sort(sort)
    has_snapshots = normalize_has_snapshots_filter(has_snapshots)
    needs_snapshot_counts = sort.startswith("snapshots_")

    queryset = Tag.objects.select_related("created_by")
    memberships = _tag_snapshot_memberships()
    if needs_snapshot_counts:
        queryset = annotate_tag_snapshot_counts(queryset)

    query = normalize_tag_name(query)
    if query:
        queryset = queryset.filter(name__icontains=query)

    created_by = normalize_created_by_filter(created_by)
    if created_by:
        queryset = queryset.filter(created_by_id=int(created_by))

    year = normalize_created_year_filter(year)
    if year:
        queryset = queryset.filter(created_at__year=int(year))

    if has_snapshots != "all" and not needs_snapshot_counts:
        queryset = queryset.annotate(has_snapshot=Exists(memberships))

    if has_snapshots == "yes":
        queryset = queryset.filter(num_snapshots__gt=0) if needs_snapshot_counts else queryset.filter(has_snapshot=True)
    elif has_snapshots == "no":
        queryset = queryset.filter(num_snapshots=0) if needs_snapshot_counts else queryset.filter(has_snapshot=False)

    if sort == "name_asc":
        queryset = queryset.order_by(Lower("name"), "id")
    elif sort == "name_desc":
        queryset = queryset.order_by(Lower("name").desc(), "-id")
    elif sort == "created_asc":
        queryset = queryset.order_by(F("created_at").asc(nulls_first=True), "id", Lower("name"))
    elif sort == "snapshots_desc":
        queryset = queryset.order_by(F("num_snapshots").desc(nulls_last=True), F("created_at").desc(nulls_last=True), "-id", Lower("name"))
    elif sort == "snapshots_asc":
        queryset = queryset.order_by(F("num_snapshots").asc(nulls_first=True), Lower("name"), "id")
    else:
        queryset = queryset.order_by(F("created_at").desc(nulls_last=True), "-id", Lower("name"))

    return queryset


def add_snapshot_counts(tags: list[Tag], snapshot_queryset: QuerySet[Snapshot] | None = None) -> None:
    tag_ids = [tag.pk for tag in tags]
    if not tag_ids:
        return

    queryset = SnapshotTag.objects.filter(tag_id__in=tag_ids)
    if snapshot_queryset is not None:
        queryset = queryset.filter(snapshot_id__in=snapshot_queryset.values("id"))
    counts = {int(row["tag_id"]): row["num_snapshots"] for row in queryset.values("tag_id").annotate(num_snapshots=Count("*"))}
    for tag in tags:
        tag.num_snapshots = counts.get(int(tag.pk), 0)


def get_tag_creator_choices() -> list[tuple[str, str]]:
    rows = (
        Tag.objects.filter(created_by__isnull=False)
        .values_list("created_by_id", "created_by__username")
        .order_by(Lower("created_by__username"), "created_by_id")
        .distinct()
    )
    return [(str(user_id), username or f"User {user_id}") for user_id, username in rows]


def get_tag_year_choices() -> list[str]:
    years = Tag.objects.exclude(created_at__isnull=True).dates("created_at", "year", order="DESC")
    return [str(year.year) for year in years]


def get_tag_by_ref(tag_ref: str | int) -> Tag:
    if isinstance(tag_ref, int):
        return Tag.objects.get(pk=tag_ref)

    ref = str(tag_ref).strip()
    if ref.isdigit():
        return Tag.objects.get(pk=int(ref))

    decoded = unquote(ref)
    return Tag.objects.get(name__iexact=decoded)


def get_or_create_tag(name: str, created_by: User | None = None) -> tuple[Tag, bool]:
    defaults = {"created_by": created_by} if created_by is not None else None
    return Tag.get_or_create_by_name(name, defaults=defaults)


def rename_tag(tag: Tag, name: str) -> Tag:
    normalized_name = normalize_tag_name(name)
    # Tag.save() decodes sanitized text before storing it (e.g. "A & B").
    # Look up that stored spelling so literals are neither renamed twice nor
    # missed by the case-insensitive conflict check.
    stored_name = unescape(normalized_name).strip()
    if not stored_name:
        raise ValueError("Tag name is required")
    conflicts = Tag.objects.filter(name__iexact=stored_name).exclude(pk=tag.pk)
    if existing := conflicts.first():
        raise ValueError(f'Tag "{existing.name}" already exists')

    if tag.name != stored_name:
        tag.name = normalized_name
        try:
            with transaction.atomic():
                tag.save(update_fields=["name", "modified_at"])
        except IntegrityError:
            if existing := conflicts.first():
                raise ValueError(f'Tag "{existing.name}" already exists') from None
            raise
    return tag


def delete_tag(tag: Tag) -> tuple[int, dict[str, int]]:
    return tag.delete()


def _display_snapshot_title(snapshot: Snapshot) -> str:
    title = (snapshot.title or "").strip()
    url = (snapshot.url or "").strip()
    if not title:
        return url

    normalized_title = title.lower()
    if normalized_title == "pending..." or normalized_title == url.lower():
        return url
    return title


def _build_snapshot_preview(snapshot: Snapshot, request: HttpRequest | None = None, config: Any | None = None) -> dict[str, Any]:
    return {
        "id": str(snapshot.pk),
        "title": _display_snapshot_title(snapshot),
        "url": snapshot.url,
        "favicon_url": build_snapshot_role_output_url(
            snapshot,
            "list_icon",
            request=request,
            config=config,
            archive_results=snapshot._list_icon_results,
            fallback_to_default=True,
        ),
        "admin_url": reverse("admin:core_snapshot_change", args=[snapshot.pk]),
        "archive_url": build_snapshot_detail_url(snapshot.archive_path_from_db, request=request, config=config),
        "downloaded_at": snapshot.downloaded_at.isoformat() if snapshot.downloaded_at else None,
    }


def _build_snapshot_preview_map(
    tags: list[Tag],
    request: HttpRequest | None = None,
    preview_limit: int = TAG_SNAPSHOT_PREVIEW_LIMIT,
) -> dict[int, list[dict[str, Any]]]:
    tag_ids = [tag.pk for tag in tags]
    if not tag_ids or preview_limit <= 0:
        return {}

    snapshot_tags = (
        SnapshotTag.objects.filter(tag_id__in=tag_ids)
        .select_related("snapshot__crawl__created_by")
        .prefetch_related(
            Prefetch(
                "snapshot__archiveresult_set",
                queryset=ArchiveResult.objects.filter(
                    plugin__in=get_snapshot_role_names("list_icon"),
                    status=ArchiveResult.StatusChoices.SUCCEEDED,
                ).only(
                    "snapshot_id",
                    "plugin",
                    "status",
                    "output_str",
                    "output_files",
                ),
                to_attr="_list_icon_results",
            ),
        )
        .order_by(
            "tag_id",
            F("snapshot__downloaded_at").desc(nulls_last=True),
            F("snapshot__created_at").desc(nulls_last=True),
            F("snapshot_id").desc(),
        )
    )

    preview_map: dict[int, list[dict[str, Any]]] = defaultdict(list)
    config = get_config()
    for snapshot_tag in snapshot_tags:
        previews = preview_map[snapshot_tag.tag_id]
        if len(previews) >= preview_limit:
            continue
        previews.append(_build_snapshot_preview(snapshot_tag.snapshot, request=request, config=config))
    return preview_map


def build_tag_card(tag: Tag, snapshot_previews: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    count = tag.__dict__.get("num_snapshots")
    if count is None:
        count = tag.snapshot_set.count()
    tag_query = f"?tag={tag.pk}"
    return {
        "id": tag.pk,
        "name": tag.name,
        "slug": tag.slug,
        "num_snapshots": count,
        "filter_url": reverse("admin:core_snapshot_changelist") + tag_query,
        "edit_url": f"/admin/core/tag/{tag.pk}/change/",
        "export_urls_url": reverse("api-1:snapshot_export", args=["txt"]) + tag_query,
        "export_jsonl_url": reverse("api-1:snapshot_export", args=["jsonl"]) + tag_query,
        "rename_url": f"/api/v1/core/tag/{tag.pk}/rename",
        "delete_url": reverse("api-1:delete_tag", args=[tag.pk]),
        "snapshots": snapshot_previews or [],
    }


def build_tag_cards(
    query: str = "",
    request: HttpRequest | None = None,
    limit: int | None = None,
    preview_limit: int = TAG_SNAPSHOT_PREVIEW_LIMIT,
    sort: str = "created_desc",
    created_by: str = "",
    year: str = "",
    has_snapshots: str = "all",
) -> list[dict[str, Any]]:
    sort = normalize_tag_sort(sort)
    has_snapshots = normalize_has_snapshots_filter(has_snapshots)
    needs_snapshot_count_annotation = sort.startswith("snapshots_")
    queryset = get_matching_tags(
        query=query,
        sort=sort,
        created_by=created_by,
        year=year,
        has_snapshots=has_snapshots,
    )
    if limit is not None:
        queryset = queryset[:limit]

    tags = list(queryset)
    if not needs_snapshot_count_annotation:
        add_snapshot_counts(tags)
    preview_map = _build_snapshot_preview_map(tags, request=request, preview_limit=preview_limit)
    return [build_tag_card(tag, snapshot_previews=preview_map.get(tag.pk, [])) for tag in tags]
