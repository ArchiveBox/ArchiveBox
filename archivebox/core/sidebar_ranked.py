"""Short-lived, visibility-scoped counts for Library sidebar ordering."""

from collections.abc import Iterable, Callable
from datetime import datetime, timezone
from heapq import nsmallest
from hashlib import sha256
from types import SimpleNamespace

from django.db import connections
from django.db.models import BigIntegerField, Case, Count, DateTimeField, Exists, Max, OuterRef, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django_compact_uuid import compact_uuid

from archivebox.core.domain_grouping import domain_search_term, group_domain_key
from archivebox.core.snapshot_list_cache import read_snapshot_list, save_snapshot_list
from archivebox.core.tag_util import SnapshotTag, _tag_snapshot_memberships


def _totals(key, using, build):
    connection = connections[using]
    if connection.in_atomic_block:
        return build()
    # Reuse the collection-local scratch cache across web workers, without
    # placing private rankings in the public namespace or retaining them in RAM.
    prefix = sha256(f"{using}:{connection.settings_dict['NAME']}".encode()).hexdigest()[:16]
    scope = ":".join(str(part) for part in key)
    cache_key = f"library-sidebar:{prefix}:{scope}"
    totals = read_snapshot_list(cache_key)
    if totals is None:
        # Only cache I/O is optional. Never hide failures in the ranking query.
        totals = build()
        save_snapshot_list(cache_key, totals, timeout=30)
    return totals


def _sort_value(sort, metric):
    if sort in {"count", "size"}:
        return -(metric or 0)
    # Missing snapshots sort after any real capture.
    return -metric.timestamp() if metric is not None else 1e20


def _rank[T](entries: Iterable[T], order: Callable[[T], tuple], cursor, limit):
    if cursor is not None:
        boundary = tuple(cursor)
        entries = (entry for entry in entries if order(entry) > boundary)
    rows = nsmallest(limit + 1, entries, key=order)
    # The cursor is based on the sorted grouping identity, not a potentially
    # different representative snapshot.
    return rows[:limit], list(order(rows[limit - 1])) if len(rows) > limit else None


def ranked_tags_page(tags, *, public, sort, cursor, limit, scope=None):
    from archivebox.core.models import Snapshot
    from archivebox.core.permissions import public_snapshots_queryset

    # Public totals can be cached, but a queued deletion must immediately
    # stop advertising a tag just as it leaves the public snapshot list.
    published = public_snapshots_queryset(Snapshot.objects.using(tags.db)) if public and scope is None else None

    def collect():
        memberships = SnapshotTag.objects.using(tags.db).order_by()
        if scope is not None:
            # A member search has no reusable collection-wide total. Filter
            # the tag names first, then aggregate only their visible assignments.
            memberships = memberships.filter(snapshot__in=scope)
            if tags.query.where:
                memberships = memberships.filter(tag_id__in=tags.order_by().values("pk"))
        elif published is not None:
            memberships = memberships.filter(snapshot__in=published)
        aggregates = memberships.values("tag_id").annotate(
            total=Count("*"),
            metric={"count": Count("*"), "size": Sum("snapshot__output_size"), "newest": Max("snapshot__created_at")}[sort],
        )
        return {int(row["tag_id"]): (row["total"], row["metric"]) for row in aggregates if row["tag_id"] is not None}

    # A member's result set can change on every membership edit. Only
    # collection-wide and anonymous totals belong in the shared cache.
    stats = collect() if scope is not None else _totals(("tags", public, sort), tags.db, collect)
    if published is not None:
        # Cache age must not make a tag with no remaining public captures visible.
        tags = tags.filter(Exists(_tag_snapshot_memberships().filter(snapshot__in=published)))
    # Fresh scoped totals already prove membership without a second probe per tag.
    entries = (
        (pk, name, *stats.get(pk, (0, None))) for pk, name in tags.order_by().values_list("pk", "name") if scope is None or pk in stats
    )
    rows, next_key = _rank(
        entries,
        lambda row: (_sort_value(sort, row[3]), row[1].casefold(), row[0]),
        cursor,
        limit,
    )
    return [SimpleNamespace(pk=pk, name=name, has_snapshots=bool(total)) for pk, name, total, _ in rows], next_key


def ranked_domains_page(snapshots, term, *, public, sort, cursor, limit, member=False):
    def collect():
        groups = {}
        hosts = snapshots.filter(reversed_domain__gt="").order_by().values("reversed_domain")
        if sort != "name":
            alias, annotation = ("metric", {"count": Count("*"), "size": Sum("output_size"), "newest": Max("created_at")}[sort])
            hosts = hosts.annotate(**{alias: annotation})
        else:
            hosts = hosts.distinct()
        fields = ("reversed_domain",) if sort == "name" else ("reversed_domain", "metric")
        for key, *value in hosts.values_list(*fields).iterator(chunk_size=1000):
            name, scope = group_domain_key(key)
            metric = value[0] if value else 0
            if name in groups:
                _, prev_key, prev_metric = groups[name]
                metric = prev_metric + metric if sort in {"count", "size"} else max(prev_metric, metric)
                key = min(prev_key, key)
            groups[name] = (scope, key, metric)
        return groups

    groups = collect() if member else _totals(("domains", public, sort), snapshots.db, collect)
    needle = domain_search_term(term)
    entries = ((name, *row) for name, row in groups.items() if needle in name.casefold())
    if sort == "name":
        order = lambda row: (row[0].casefold(), row[1])  # noqa: E731
    else:
        order = lambda row: (_sort_value(sort, row[3]), row[0].casefold(), row[1])  # noqa: E731
    rows, next_key = _rank(entries, order, cursor, limit)
    return {name: (scope, key) for name, scope, key, _ in rows}, next_key


def annotate_snapshot_metric(objects, scope, sort, *, user=None):
    from archivebox.core.permissions import scoped_records
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterRun

    empty = datetime(1, 1, 1, tzinfo=timezone.utc) if sort == "newest" else 0
    field = DateTimeField() if sort == "newest" else BigIntegerField()
    if scope == "persona" and (user is None or user.is_superuser):

        def collect():
            # Older collections lack a persona_id index. Read the crawl mapping
            # once, not once per persona, and reuse the existing sidebar cache.
            # Group by the indexed crawl_id before joining in Python so large
            # crawl configs/seed lists are not reread for every snapshot either.
            personas = dict(Crawl.objects.using(objects.db).order_by().values_list("pk", "persona_id"))
            totals = {}
            metrics = (
                Snapshot.objects.using(objects.db)
                .order_by()
                .values("crawl_id")
                .annotate(
                    count=Count("*"),
                    size=Sum("output_size"),
                    newest=Max("created_at"),
                )
            )
            for row in metrics.iterator(chunk_size=1000):
                if persona := personas.get(row["crawl_id"]):
                    total = totals.setdefault(persona, {"count": 0, "size": 0, "newest": None})
                    total["count"] += row["count"]
                    total["size"] += row["size"] or 0
                    total["newest"] = max(filter(None, (total["newest"], row["newest"])), default=None)
            return totals

        totals = _totals(("personas",), objects.db, collect)
        return objects.annotate(
            sort_metric=Case(
                *(When(pk=pk, then=Value(metrics[sort])) for pk, metrics in totals.items()),
                default=Value(empty),
                output_field=field,
            ),
        )

    # Match the snapshot list's importer provenance. A crawl may have multiple
    # runs, so use a semijoin before counting captures or summing their bytes.
    if scope == "importer":
        crawls = ImporterRun.objects.filter(source_id=OuterRef(OuterRef("pk")), action=ImporterRun.Action.IMPORT).values("crawl_id")
        snapshots = Snapshot.objects.using(objects.db).filter(crawl_id__in=crawls)
    else:
        relation = {"crawl_schedule": "crawl__schedule_id", "crawl": "crawl_id", "persona": "crawl__persona_id"}[scope]
        snapshots = Snapshot.objects.using(objects.db).filter(**{relation: OuterRef("pk")})
    if user is not None:
        snapshots = scoped_records(user, snapshots)
    # COUNT(*) can use the existing crawl_id covering index. Counting UUIDs
    # instead forces SQLite to fetch every potentially large snapshot row.
    metric = {"count": Count("*"), "size": Sum("output_size"), "newest": Max("created_at")}[sort]
    totals = snapshots.order_by().annotate(group=Value(1)).values("group").annotate(metric=metric)
    return objects.annotate(sort_metric=Coalesce(Subquery(totals.values("metric")), Value(empty), output_field=field))


def sidebar_cursor_filter(order, cursor):
    """Seek after a stable metric/name/ID tuple without OFFSET scans."""
    if not isinstance(cursor, list) or len(cursor) != len(order):
        raise ValueError("Invalid sidebar cursor")
    after, equal = Q(pk__in=[]), Q()
    for column, value in zip(order, cursor, strict=True):
        field = column.lstrip("-")
        value = compact_uuid(value) if field == "pk" else value
        after |= equal & Q(**{field + ("__lt" if column.startswith("-") else "__gt"): value})
        equal &= Q(**{field: value})
    return after


def sidebar_cursor_key(row, order):
    key = []
    for column in order:
        field = column.lstrip("-")
        value = row[field] if isinstance(row, dict) else getattr(row, field)
        key.append(value.isoformat() if isinstance(value, datetime) else str(value) if field == "pk" else value)
    return key
