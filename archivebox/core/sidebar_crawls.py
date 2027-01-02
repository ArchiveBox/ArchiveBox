"""Crawls grouped by their local creation date in the snapshot library."""

import re
from datetime import timezone as fixed_timezone
from urllib.parse import urlsplit

from django.db.models import Q
from django.db.models.functions import Substr, TruncDay
from django.urls import reverse
from django.utils import timezone

from archivebox.core.permissions import scoped_records
from archivebox.core.sidebar import _sidebar_sort
from archivebox.core.sidebar_ranked import _rank, annotate_snapshot_metric, sidebar_cursor_filter, sidebar_cursor_key
from archivebox.core.sidebar_schedules import crawl_actions
from archivebox.crawls.models import Crawl
from archivebox.search.query import crawl_date_filters
from django_compact_uuid import compact_uuid


def crawl_sidebar_allowed(request):
    user = request.user
    return user.is_active and user.is_staff and (user.has_perm("crawls.view_crawl") or user.has_perm("crawls.change_crawl"))


def crawl_add_actions(request):
    if not crawl_sidebar_allowed(request) or not request.user.has_perm("crawls.add_crawl"):
        return []
    return [{"label": "New Crawl", "url": reverse("admin:crawls_crawl_add")}]


def _crawl_name(row):
    # The CLI and Add page record the invoking command as the default label.
    # Prefer its seed hostname, without credentials, arguments or query strings.
    label = row["label"].strip()
    if not re.match(r"^(?:\S+@\S+ \$ |archivebox\s+|Scheduled import:\s*https?://)", label, re.I):
        label = re.sub(r"^(?:scheduled\s+)?(?:crawl|import)\b(?:\s+(?:of|from|for)\b)?[\s:–—-]*", "", label, flags=re.I)
        if label:
            return label
    for _, url in Crawl.iter_url_lines(row["seed"]):
        try:
            if hostname := urlsplit(url).hostname:
                return hostname
        except ValueError:
            continue
    return str(row["pk"])[-8:] if "pk" in row else str(Crawl._meta.verbose_name)


def _date_entry(key, *, expand=False, loaded=False):
    parent, _, name = key.rpartition("-")
    return {
        "id": key,
        "parent_id": parent,
        "name": name,
        "depth": key.count("-"),
        "scope": "crawl_date",
        "filter_value": key,
        "icon_symbol": "library-smart",
        "has_children": True,
        "expand": expand,
        "children_loaded": loaded,
    }


def crawl_entries_page(request, *, term, parent, cursor, limit):
    if not crawl_sidebar_allowed(request):
        return [], None
    # The browser cookie produces offsets named "-0800". Django's SQLite
    # date functions parse that as 800 hours, so use the canonical UTC-08:00.
    tz = timezone.get_current_timezone()
    if isinstance(tz, fixed_timezone):
        tz = fixed_timezone(tz.utcoffset(None))
    rows = scoped_records(request.user, Crawl.objects.all())
    if parent:
        rows = rows.filter(**crawl_date_filters(parent))
    try:
        raw_id = request.GET.get("crawl")
        selected = compact_uuid(str(raw_id)) if raw_id and not term else None
    except ValueError:
        selected = None
    if not term and len(parent) < 10:
        # DISTINCT over real crawls omits empty dates, including today. Fetch
        # only the requested level and keep calendar siblings newest first.
        kind, width = {0: ("year", 4), 4: ("month", 7), 7: ("day", 10)}[len(parent)]
        reveal = request.GET.get("crawl_date", "")
        if selected and (created := rows.filter(pk=selected).values_list("created_at", flat=True).first()):
            reveal = timezone.localdate(created).isoformat()
        if cursor:
            rows = rows.filter(created_at__lt=crawl_date_filters(cursor[0])["created_at__gte"])
        dates = rows.datetimes("created_at", kind, order="DESC", tzinfo=tz)[: limit + 1]
        keys = [date.date().isoformat()[:width] for date in dates]
        next_key = [keys[limit - 1]] if len(keys) > limit else None
        return [_date_entry(key, expand=reveal.startswith(key)) for key in keys[:limit]], next_key

    # Keep long seed lists and frozen crawl configs out of sidebar responses.
    rows = rows.annotate(seed=Substr("urls", 1, 512)).values("pk", "created_at", "label", "seed")
    if term:
        rows = rows.filter(Q(label__icontains=term) | Q(seed__icontains=term)).annotate(day=TruncDay("created_at", tzinfo=tz))
    if cursor and selected:
        rows = rows.exclude(pk=selected)
    sort = _sidebar_sort(request)
    if sort == "name":
        # Match the compact name users see, including JSONL-derived hostnames.
        page, next_key = _rank(
            rows.order_by().iterator(chunk_size=1000),
            lambda row: (-timezone.localdate(row["created_at"]).toordinal(), _crawl_name(row).casefold(), str(row["pk"])),
            cursor,
            limit,
        )
    else:
        order = ("-sort_metric", "-created_at", "-pk")
        if term:
            order = ("-day", *order)
        rows = annotate_snapshot_metric(rows, "crawl", sort, user=request.user)
        if cursor:
            rows = rows.filter(sidebar_cursor_filter(order, cursor))
        page = list(rows.order_by(*order)[: limit + 1])
        next_key = sidebar_cursor_key(page[limit - 1], order) if len(page) > limit else None
        page = page[:limit]
    if selected and not cursor and all(row["pk"] != selected for row in page):
        if selected_row := rows.filter(pk=selected).first():
            page.append(selected_row)

    entries = []
    seen = set()
    for row in page:
        day = timezone.localdate(row["created_at"]).isoformat()
        if term:
            # Search returns matching leaves with their ancestors in one page,
            # so opening a result cannot pull in unrelated siblings.
            for key in (day[:4], day[:7], day):
                if key not in seen:
                    entries.append(_date_entry(key, loaded=True))
                    seen.add(key)
        pk = str(row["pk"])
        entries.append(
            {
                "id": pk,
                "name": _crawl_name(row),
                "parent_id": day,
                "depth": 3,
                "scope": "crawl",
                "filter_value": pk,
                **crawl_actions(request.user, pk),
            },
        )
    return entries, next_key
