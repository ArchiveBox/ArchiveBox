__package__ = "archivebox.misc"

from collections.abc import Callable
from typing import cast
from django.core.paginator import Paginator
from django.db import DatabaseError, connections
from django.db.models import Exists, F, OrderBy, OuterRef, QuerySet
from django.utils.functional import cached_property


def snapshot_page_count(queryset, *, milliseconds=200):
    """A slow display total must leave the existing Previous/Next links usable."""
    from archivebox.misc.db import preview_query_budget, preview_timed_out

    try:
        with preview_query_budget(queryset.db, milliseconds):
            return queryset.order_by().values("pk").count()
    except DatabaseError as error:
        if not preview_timed_out(error):
            raise
        return None


class AcceleratedPaginator(Paginator):
    """Paginator that accepts exact count hints for already-optimized query paths."""

    @cached_property
    def count(self) -> int:
        if not isinstance(self.object_list, QuerySet):
            return super().count

        query = self.object_list.query
        count_hint = self.object_list.__dict__.get("_archivebox_count_hint")
        if count_hint is None:
            count_hint = query.__dict__.get("_archivebox_count_hint")
        if count_hint is not None:
            if callable(count_hint):
                return cast(Callable[[], int], count_hint)()
            return cast(int, count_hint)

        return super().count

    def page_links(self, page_num, page_url):
        page_links = {}
        for width, neighbors in (("compact", 1), ("medium", 4), ("wide", 8)):
            # Merge Django's ranges so each page link is rendered once.
            # The left and right ellipses occupy separate positions.
            before_current = True
            for number in self.get_elided_page_range(page_num, on_each_side=neighbors, on_ends=1):
                if isinstance(number, int):
                    position = (number, 0)
                    before_current = before_current and number != page_num
                else:
                    position = (1, 1) if before_current else (self.num_pages, -1)
                page_links.setdefault(position, {"number": number, "widths": []})["widths"].append(width)
        links = [link for _, link in sorted(page_links.items())]
        for link in links:
            number = link["number"]
            link["url"] = page_url(number) if isinstance(number, int) else None
        return links


def field_has_index(field):
    return (
        field.db_index
        or field.unique
        or any(index.fields_orders and index.fields_orders[0][0] == field.name for index in field.model._meta.indexes)
    )


def indexed_order_field(queryset):
    """Only probe an order that can start from an existing index."""
    ordering = queryset.query.order_by or queryset.model._meta.ordering
    if not ordering:
        return None
    first = ordering[0]
    if isinstance(first, OrderBy) and isinstance(first.expression, F):
        first = getattr(first.expression, "name")
    if not isinstance(first, str):
        return None
    name = first.lstrip("-")
    meta = queryset.model._meta
    field = meta.pk if name == "pk" else next((f for f in meta.concrete_fields if f.name == name), None)
    if field and field_has_index(field):
        return field
    return None


def snapshot_page(queryset, *, base_queryset, start, size, count=None):
    return list(iter_snapshot_page(queryset, base_queryset=base_queryset, start=start, size=size, count=count))


def direct_snapshot_page(queryset):
    """Avoid repeating a related search for every speculative order-index probe."""
    from archivebox.search.language import sql_predicate_cost

    # Inspect the finished predicate. Folders, viewer defaults and explicit
    # searches can all contribute parts of the same query. PostgreSQL can
    # choose a producer scan or walk the order index in a single LIMIT.
    return connections[queryset.db].vendor == "postgresql" and any(sql_predicate_cost(queryset.query.where)[:2])


def has_correlated_lookup(expression):
    # Only per-row subqueries pay the cost of visiting every related record
    # before a sort. Independent IN queries can seek their own sparse matches.
    if isinstance(expression, Exists):
        return bool(expression.query.get_external_cols())
    if getattr(expression, "subquery", False):
        return False
    if hasattr(expression, "get_cost_expressions"):
        children = expression.get_cost_expressions()
    elif hasattr(expression, "get_source_expressions"):
        children = expression.get_source_expressions()
    else:
        return False
    return any(has_correlated_lookup(child) for child in children)


def iter_snapshot_page(queryset, *, base_queryset, start, size, count=None, chunk_size=128):
    """Read a page plus lookahead, probing the existing order index first.

    Folder/status indexes can make SQLite sort a million matching rows before
    LIMIT. A bounded prefix of the order index avoids that for dense results;
    sparse queries fall back to their own indexes. The original queryset remains
    untouched for exports and select-across actions.
    """
    # If an indexed exact count is already available, a small filtered scope
    # needs no speculative scan of unrelated rows. This is bounded by the same
    # maximum 1,000 * 8 candidates as the order-index probe below.
    if queryset._result_cache is not None:
        yield from queryset[start : start + size]
        return
    if direct_snapshot_page(queryset):
        # A page is already bounded. Don't open a server-side cursor and
        # pay a PostgreSQL round trip per row when streaming one ID at a time.
        yield from queryset[start : start + size]
        return
    if count is not None and count <= 8000:
        yield from queryset[start : start + size].iterator(chunk_size=chunk_size)
        return
    ordering = queryset.query.order_by or queryset.model._meta.ordering
    fields = {field.name: field for field in queryset.model._meta.concrete_fields}
    fields["pk"] = queryset.model._meta.pk
    # SQLite orders NULLs first in a bare ascending order. Its index still has
    # to sort the whole leading group by the tiebreaker for every bounded slice.
    nulls_first_with_ties = (
        len(ordering) > 1
        and isinstance(ordering[0], str)
        and ordering[0] in fields
        and fields[ordering[0]].null
        and connections[queryset.db].vendor == "sqlite"
    )
    if (
        queryset.query.where
        and start + size < 1000
        and not nulls_first_with_ties
        and indexed_order_field(queryset) is not None
        and all(
            (isinstance(field, str) and field.lstrip("-") in fields)
            or (isinstance(field, OrderBy) and isinstance(field.expression, F) and getattr(field.expression, "name") in fields)
            for field in ordering
        )
    ):
        # Keep the bounded IDs inside SQL; hydrating and rebinding thousands of
        # UUIDs cost more than the index probe itself.
        ordered_ids = queryset.model.objects.order_by(*ordering).values_list("pk", flat=True)
        # For a first page, publish the first handful before checking hundreds
        # of expensive predicates (e.g. JSON output paths). Disjoint slices
        # of the same order preserve page order and never repeat a candidate.
        total = start + size
        initial_limit = total * 8
        stops = (initial_limit,)
        if not start:
            stops = (min(16, size), size, initial_limit, min(total * 16, 8000), min(total * 24, 8000))
        candidate = queryset.filter(pk=OuterRef("pk"))
        candidate.query._archivebox_candidate_row = True
        if connections[queryset.db].vendor == "sqlite" and has_correlated_lookup(queryset.query.where):
            # A selective-looking equality can displace the order index. A
            # full filtered sort then runs every correlated lookup before it
            # yields anything. Walk the order index and test the entire scoped
            # expression by PK, stopping as soon as this page is complete.
            ordered = base_queryset.filter(Exists(candidate)).order_by(*ordering)
            yield from ordered[start : start + size].iterator(chunk_size=chunk_size)
            return
        lower = 0
        for upper in dict.fromkeys(stops):
            # With enough matches in the initial window, the next few index
            # ranges can fill the page before a filtered sort scans the scope.
            # Keep the normal filtered plan for sparse or empty results.
            if lower == initial_limit and (total - size) * 3 < total:
                break
            probe = base_queryset.filter(pk__in=ordered_ids[lower:upper]).filter(Exists(candidate)).order_by(*ordering)
            served = 0
            for pk in probe[start : start + size].iterator(chunk_size=chunk_size):
                served += 1
                yield pk
            if served == size:
                return
            size -= served
            lower = upper
        start = total - size
    yield from queryset[start : start + size].iterator(chunk_size=chunk_size)
