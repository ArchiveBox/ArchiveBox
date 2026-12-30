__package__ = "archivebox.core"

from django.forms import ModelChoiceField
import json
import re
from copy import copy
from html import escape
from typing import cast, TYPE_CHECKING
from urllib.parse import urlsplit

from django.contrib import admin, messages
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.core.exceptions import EmptyResultSet, PermissionDenied, ValidationError
from django.core.paginator import InvalidPage
from django.urls import path, re_path, reverse, reverse_lazy
from django.shortcuts import get_object_or_404, redirect, render
from django.http import HttpResponse, HttpResponseBadRequest, Http404, HttpRequest
from django.utils import timezone
from django.utils.dateformat import DateFormat
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.cache import patch_vary_headers
from django.utils.translation import gettext, gettext_lazy
from django.db.models import BooleanField, Count, Prefetch
from django.db.models.expressions import Col, RawSQL
from django.db.models.lookups import Lookup
from django.db.models.sql.where import WhereNode
from django import forms
from django.template import Context, Template, RequestContext
from django.template.loader import render_to_string
from django.contrib.admin.helpers import ActionForm, ACTION_CHECKBOX_NAME
from django.contrib.admin.options import ActionLocation

from archivebox.core.permissions import personal_snapshots, is_superuser, scoped_records
from archivebox.config.common import get_config
from archivebox.misc.util import htmldecode, urldecode
from django_queryset_pagination.paginators import (
    AcceleratedPaginator,
    direct_queryset_page,
    field_has_index,
    indexed_order_field,
    queryset_page,
    queryset_page_count,
)
from archivebox.misc.logging_util import printable_filesize
from archivebox.misc.serve_static import serve_static_with_byterange_support
from archivebox.search.admin import SearchResultsAdminMixin, SearchResultsChangeList, cached_search_rank_page
from django_search_stream import search_row_cursor
from archivebox.search.views import snapshot_search_stream_view, streamed_page_ids
from archivebox.search.query import (
    SNAPSHOT_PROVENANCE_SCOPES,
    IncompleteSearch,
    apply_snapshot_filters,
    require_snapshot_provenance_permissions,
)
from archivebox.core.routes_util import (
    build_snapshot_detail_path,
    build_snapshot_detail_url,
    build_snapshot_export_urls,
    build_snapshot_files_url,
    build_snapshot_role_output_url,
    build_snapshot_zip_url,
    get_snapshot_output_anchor,
)
from archivebox.core.exports import SIDEBAR_LABEL_PARAMS
from django_tag_editor.tag_colors import tag_color_style
from archivebox.core.tag_util import get_or_create_tag
from archivebox.core.templatetags.core_tags import snapshot_thumbnail, snapshot_url_text
from archivebox.plugins.hooks import discover_hooks
from archivebox.plugins.discovery import (
    BUILTIN_PLUGINS_DIR,
    get_plugin_catalog,
    get_plugin_icon,
    get_plugin_icon_asset,
    get_snapshot_list_views,
)
from archivebox.plugins.output_groups import (
    OUTPUT_GROUPS,
    display_plugin_name,
    output_plugin_order,
    plugin_icon_is_hidden,
    plugin_output_sizes,
)

from archivebox.base_models.admin import BaseModelAdmin, ConfigEditorMixin

from archivebox.core.models import Tag, Snapshot, ArchiveResult, Folder
from archivebox.core.list_results_util import favicon_results, load_snapshot_list_results, snapshot_favicon_data
from archivebox.crawls.models import Crawl
from django_admin_timing import timed_admin_view
from archivebox.core.snapshot_list_cache import read_snapshot_list, snapshot_list_key
from archivebox.core.admin_archiveresults import render_archiveresults_list
from archivebox.progressmonitor.views import progress_endpoint
from archivebox.core.admin_permissions import PermissionsAdminMixin
from archivebox.core.permissions import (
    PERMISSIONS_CHOICES,
    PERMISSIONS_META,
    normalize_permissions,
)
from archivebox.core.widgets import FolderPicker, TagEditorWidget, InlineTagEditorWidget


GLOBAL_CONTEXT = {}

SNAPSHOT_PERMISSION_META = PERMISSIONS_META


if TYPE_CHECKING:
    from archivebox.core.list_results_util import ListResult
    from django.contrib.admin.options import _FieldOpts
    from django.contrib.admin.options import _FieldsetSpec


class SnapshotActionForm(ActionForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Define tags field in __init__ to avoid database access during app initialization
        self.fields["tags"] = forms.CharField(
            label="",
            required=False,
            widget=TagEditorWidget(attrs={"placeholder": "Edit tags...", "aria-label": "Edit tags"}),
        )
        self.fields["folder_destination"] = forms.ModelChoiceField(
            queryset=Folder.objects.destinations(),
            required=False,
            label="Folder",
            empty_label="No folder",
            widget=FolderPicker(destination=True),
        )

    def clean_tags(self):
        """Parse comma-separated tag names without touching the DB."""
        tags_str = self.cleaned_data.get("tags", "")
        if not tags_str:
            return []

        return [name.strip() for name in tags_str.split(",") if name.strip()]


class SnapshotDomainListFilter(admin.SimpleListFilter):
    title = "domain"
    parameter_name = "domain"

    def lookups(self, request, model_admin):
        value = self.value()
        return [(value, value)] if value else []

    def queryset(self, request, queryset):
        try:
            return apply_snapshot_filters(queryset, domain=request.GET.getlist("domain"))
        except (ValueError, ValidationError):
            return queryset.none()


class SnapshotFolderListFilter(admin.SimpleListFilter):
    title = "folder"
    parameter_name = "folder"
    template = "django_record_picker/record_filter.html"
    picker_label = gettext_lazy("Find a folder")
    picker_endpoint = reverse_lazy("api-1:folders_autocomplete")

    @staticmethod
    def selected_folder(request):
        if folder_id := request.GET.get("folder"):
            try:
                # Full pages already loaded the tree. Streamed searches skip
                # the sidebar but still need the same viewer and ordering.
                folders = getattr(request, "_archivebox_folders_by_id", None)
                if folders is None:
                    return scoped_records(request.user, Folder.objects.filter(pk=folder_id)).first()
                return folders.get(Folder._meta.pk.to_python(folder_id))
            except (ValueError, ValidationError):
                return None
        return None

    def lookups(self, request, model_admin):
        if not self.value():
            return [("", "")]
        try:
            if (folders := getattr(request, "_archivebox_folders_by_id", None)) is not None:
                folder = folders.get(Folder._meta.pk.to_python(self.value()))
                return [(str(folder.pk), folder.path_label)] if folder else [("", "")]
            visible = scoped_records(request.user, Folder.objects.all())
            folders = visible.filter(pk=self.value()).only("name", "parent")
            return [(item["id"], item["name"]) for item in Folder.picker_choices(folders, visible=visible)] or [("", "")]
        except ValidationError:
            return [("", "")]

    def queryset(self, request, queryset):
        from archivebox.core.smart_folders import RuleQuery

        try:
            folders = getattr(request, "_archivebox_folders_by_id", None)
            folder = getattr(request, "_archivebox_viewer_folder", None)
            viewer = request.GET.get("viewer")
            if folder and viewer and RuleQuery.viewer_only(folder.rules) and RuleQuery.viewer_query(folder.rules, viewer):
                # The viewer is the entire predicate. Substitute its rule for
                # this request instead of intersecting two different file types.
                folder = copy(folder)
                folder.rules = {**folder.rules, "viewer": viewer}
                folders = {folder.pk: folder}
            queryset = apply_snapshot_filters(queryset, folder_id=self.value(), folders_by_id=folders)
            return RuleQuery.filter_viewer(queryset, folder.rules, viewer) if folder else queryset
        except (ValueError, ValidationError):
            return queryset.none()


class TagNameListFilter(admin.SimpleListFilter):
    title = "By tag name"
    parameter_name = "tag"
    template = "django_record_picker/record_filter.html"
    picker_label = gettext_lazy("Find a tag")
    picker_endpoint = reverse_lazy("api-1:tags_autocomplete")
    picker_inline = True

    def lookups(self, request, model_admin):
        selected = self.value()
        if selected and selected.isdigit():
            tag = scoped_records(request.user, Tag.objects.filter(pk=int(selected))).only("name").first()
            if tag:
                return [(selected, tag.name)]
        return [("", "")]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(tags__id=self.value())
        return queryset


class SnapshotPermissionsListFilter(admin.SimpleListFilter):
    title = "permission"
    parameter_name = "permissions"

    def lookups(self, request, model_admin):
        return PERMISSIONS_CHOICES

    def queryset(self, request, queryset):
        value = self.value()
        if value:
            return queryset.filter(permissions=value)
        return queryset


class SnapshotStatusListFilter(admin.SimpleListFilter):
    title = "snapshot status"
    parameter_name = "snapshot_status"

    def lookups(self, request, model_admin):
        return Snapshot.StatusChoices.choices

    def queryset(self, request, queryset):
        value = self.value()
        return apply_snapshot_filters(queryset, status=value if value in dict(Snapshot.StatusChoices.choices) else None)


class SnapshotArchiveStateListFilter(admin.SimpleListFilter):
    title = "archive state"
    parameter_name = "archive_state"

    def lookups(self, request, model_admin):
        return (
            ("downloaded", "Downloaded"),
            ("not_downloaded", "Not downloaded"),
            ("has_output", "Has saved files"),
            ("empty_output", "No saved files"),
            ("has_title", "Has title"),
            ("missing_title", "Missing title"),
        )

    def queryset(self, request, queryset):
        return apply_snapshot_filters(queryset, archive_state=self.value())


class SnapshotSizeListFilter(admin.SimpleListFilter):
    title = "size"
    parameter_name = "size"

    def lookups(self, request, model_admin):
        return (
            ("1gb", ">1GB"),
            ("500mb", ">500MB"),
            ("250mb", ">250MB"),
            ("100mb", ">100MB"),
            ("50mb", ">50MB"),
            ("25mb", ">25MB"),
        )

    def queryset(self, request, queryset):
        return apply_snapshot_filters(queryset, size=self.value())


class SnapshotResultHealthListFilter(admin.SimpleListFilter):
    title = "ArchiveResult status"
    parameter_name = "archiveresult_status"

    def lookups(self, request, model_admin):
        return (
            ("none", "No ArchiveResults"),
            ("has_results", "Has ArchiveResults"),
            ("succeeded", ">50% succeeded"),
            ("failed", ">50% failed"),
            ("running", ">50% running"),
            ("pending", ">50% queued"),
            ("noresults", ">50% noresults"),
        )

    def queryset(self, request, queryset):
        return apply_snapshot_filters(queryset, archiveresult_status=self.value())


class SnapshotChangeList(SearchResultsChangeList):
    external_count = 0
    external_rows = ()

    def get_filters_params(self, params=None):
        lookup_params = super().get_filters_params(params)
        lookup_params.pop("viewer", None)
        lookup_params.pop("sidebar", None)
        lookup_params.pop("sidebar_sort", None)
        lookup_params.pop("site_scope", None)
        lookup_params.pop("domain_search", None)
        for scope in (*SNAPSHOT_PROVENANCE_SCOPES, *SIDEBAR_LABEL_PARAMS):
            lookup_params.pop(scope, None)
        return lookup_params

    def __init__(self, request, *args, **kwargs):
        self.embedded_changelist = request.GET.get("_embedded") == "crawl"
        self.snapshot_views = {} if self.embedded_changelist else get_snapshot_list_views()
        # Resolve the viewer before Django builds the filtered queryset, so
        # paging, search streams and bulk selection see the same snapshots.
        folder = SnapshotFolderListFilter.selected_folder(request) if self.snapshot_views else None
        viewer = folder.rules.get("viewer") if folder and folder.rules else None
        self.folder_viewer = viewer if isinstance(viewer, str) and viewer in self.snapshot_views else None
        request._archivebox_viewer_folder = folder if self.folder_viewer else None
        mode = request.GET.get("viewer", self.folder_viewer)
        self.snapshot_view_plugin = mode if self.snapshot_views.get(mode, {}).get("plugin") else None
        # Django loads the result page inside ChangeList.__init__. Choose the
        # grid projection before it fetches the table's file-icon metadata.
        resolver_name = request.resolver_match.url_name
        self.snapshot_is_grid_view = (
            not self.embedded_changelist
            and not self.snapshot_view_plugin
            and (mode == "grid" or (mode != "list" and (resolver_name == "grid" or request.path.rstrip("/").endswith("/grid"))))
        )
        self.snapshot_view = self.snapshot_view_plugin or ("grid" if self.snapshot_is_grid_view else "list")
        self.snapshot_view_icon = self.snapshot_views.get(self.snapshot_view, {}).get("icon", "")
        super().__init__(request, *args, **kwargs)

    def attach_archiveresult_summaries(self, snapshots, *, grid):
        if not snapshots:
            return

        # Progress counts, file icons, favicons and thumbnails come from plain
        # rows plus the few manifest entries their links need: responses/wget
        # manifests hold thousands of entries (see list_results_util).
        list_results = load_snapshot_list_results(snapshots, images_only=True, grid=grid)
        for obj in snapshots:
            summary = list_results[obj.pk]
            obj.__dict__["_admin_output_results"] = summary.results
            obj.__dict__["_snapshot_card_results"] = summary.results
            obj.__dict__["_snapshot_thumbnail_image_paths"] = summary.thumbnail_image_paths
            if grid and obj.status == Snapshot.StatusChoices.SEALED:
                # Sealed cards display no progress, so these are only the image results.
                continue
            obj.__dict__["_admin_progress_stats"] = obj.get_progress_stats(counts=summary.status_counts + summary.unnamed_status_counts)

    @staticmethod
    def _indexed_lookup(leaf):
        # Probe simple index comparisons only. A nested ORM
        # queryset can repeat an arbitrary search even for a primary key lookup.
        return (
            isinstance(leaf, Lookup)
            and isinstance(leaf.lhs, Col)
            and leaf.lhs.target.model is Snapshot
            and field_has_index(leaf.lhs.target)
            and leaf.lookup_name in {"exact", "in", "range", "lt", "lte", "gt", "gte", "isnull"}
            and (leaf.rhs_is_direct_value() or isinstance(leaf.rhs, RawSQL))
        )

    @staticmethod
    def _indexed_scope_field(where, *, allow_union=True):
        # Ranges and alternatives on one column share an index. A second
        # field can force a table read for every matching index entry.
        # Django wraps a top-level OR in an AND, and the folder compiler
        # seeds unions with pk__in=[] which Django omits from the SQL.
        if not where.negated and len(where.children) == 1 and isinstance(where.children[0], WhereNode):
            where = where.children[0]
        if where.negated or not (where.connector == "AND" or (allow_union and where.connector == "OR")):
            return None
        if not all(SnapshotChangeList._indexed_lookup(leaf) for leaf in where.children):
            return None
        fields = {leaf.lhs.target for leaf in where.children if not (leaf.lookup_name == "in" and leaf.rhs == [])}
        return fields.pop() if len(fields) == 1 else None

    def _indexed_scope_page(self, queryset, root, offset, limit, *, search=False):
        from django.db import connections
        from django_migration_live_progress.progress import approximate_row_counts
        from django_compact_uuid import compact_uuid

        db = connections[queryset.db]
        if db.vendor != "sqlite":
            return None
        order_field = indexed_order_field(queryset)
        ordering = list(queryset.query.order_by)
        # A computed sort has no order index. Its correlated aggregates can
        # instead read matching UUIDs directly from the primary key index.
        if order_field is None and not (ordering and isinstance(ordering[0], str) and ordering[0].lstrip("-") in root.query.annotations):
            return None
        indexed = self._indexed_scope_field(queryset.query.where)
        if not search and indexed is None and not all(self._indexed_lookup(leaf) for leaf in queryset.query.where.leaves()):
            # A nested predicate can require a whole scan. Keep the bounded
            # probes in queryset_page for those filters.
            return None
        if order_field is not None and order_field == self._indexed_scope_field(queryset.query.where, allow_union=False):
            # A range ordered by the same column can seek to its boundary.
            return list(queryset[offset : offset + limit])
        rows = 0 if search else approximate_row_counts(db).get(Snapshot._meta.db_table, 0)
        if not search and not 512 <= rows <= 100_000:
            return None
        seek = order_field is not None and indexed is not None and rows >= 1024 and (offset + limit) * 8 < rows
        if seek and order_field is not None and not order_field.unique and len(ordering) > 1:
            # With long runs of equal keys SQLite must visit the whole run
            # and sort by the remaining keys before LIMIT can stop it. Read
            # only the leading index, stopping at eight distinct keys. For
            # large ties, let SQLite filter first and do a bounded top-N sort.
            prefix = Snapshot.objects.using(queryset.db).order_by(ordering[0]).values(order_field.attname)[:1024]
            sql, params = prefix.query.get_compiler(using=queryset.db).as_sql()
            with db.cursor() as cursor:
                cursor.execute(f"SELECT 1 FROM (SELECT DISTINCT * FROM ({sql}) LIMIT 1 OFFSET 7)", params)
                if cursor.fetchone() is None:
                    return list(queryset[offset : offset + limit])
        # For medium collections, intersect the two existing indexes by
        # SQLite rowid. A normal IN drives random table reads and a sort
        # for every match. Unary + lets the requested order drive instead,
        # fetching UUIDs only for matches up to the requested page.
        members = queryset.order_by().values(rid=RawSQL('"core_snapshot".rowid', ()))
        try:
            members_sql, members_params = members.query.get_compiler(using=queryset.db).as_sql()
        except EmptyResultSet:
            return []
        if seek:
            # Without counting the scope we cannot assume a dense match.
            # Cap the ordered prefix before checking membership by rowid.
            # Sparse pages fall back to the filtered sort with the same offset.
            prefix = root.order_by(*ordering).values("pk", rid=RawSQL('"core_snapshot".rowid', ()))[: (offset + limit) * 8]
            sql, params = prefix.query.get_compiler(using=queryset.db).as_sql()
            with db.cursor() as cursor:
                cursor.execute(
                    f"SELECT candidate.pk FROM ({sql}) candidate "
                    f"WHERE EXISTS (SELECT 1 FROM ({members_sql}) WHERE rid = candidate.rid) LIMIT %s OFFSET %s",
                    (*params, *members_params, limit, offset),
                )
                page = cursor.fetchall()
            if len(page) == limit:
                return [compact_uuid(row[0]) for row in page]
            return list(queryset[offset : offset + limit])
        matching = RawSQL(f"+rowid IN ({members_sql})", members_params, output_field=BooleanField())
        # Provenance filters are already part of the membership subquery.
        # Repeating them outside it makes SQLite sort by crawl again.
        if root.query.where and not root.query.annotations:
            root = Snapshot.objects.using(queryset.db).values_list("pk", flat=True)
        ordered = root.filter(matching).order_by(*ordering)
        if order_field is None:
            # Computed keys need a bounded top-N sort over all matches.
            return list(ordered[offset : offset + limit])

        # With multiple sort keys SQLite can treat a small LIMIT as a reason
        # to scan the whole table. LIMIT -1 prevents subquery flattening so
        # the index supplies ordered groups and the outer page stops the
        # coroutine after enough rows. Keep Django's entire ORDER BY intact.
        sql, params = ordered.query.get_compiler(using=queryset.db).as_sql()
        with db.cursor() as cursor:
            cursor.execute(f"SELECT * FROM ({sql} LIMIT -1) LIMIT %s OFFSET %s", (*params, limit, offset))
            return [compact_uuid(row[0]) for row in cursor.fetchall()]

    def set_page_links(self, *, has_next):
        total = self.display_result_count + self.external_count
        has_next = has_next or (self.external_count and self.page_num * self.list_per_page < total)
        self.next_page_url = self.get_query_string({"p": self.page_num + 1}, remove=["all"]) if has_next else None
        self.previous_page_url = self.get_query_string({"p": self.page_num - 1}, remove=["all"]) if self.page_num > 1 else None
        if not (self.result_count_exact or self.result_count_cached):
            return
        display_paginator = AcceleratedPaginator(range(total), self.list_per_page)
        self.display_num_pages = display_paginator.num_pages
        self.display_page_links = display_paginator.page_links(
            self.page_num,
            lambda number: self.get_query_string({"p": number}, remove=["all"]),
        )

    def get_results(self, request):
        ignored = {"p", "o", "sidebar", "sidebar_sort", *SIDEBAR_LABEL_PARAMS}
        self.snapshot_scope = {key for key, value in request.GET.items() if value and key not in ignored}
        # One tag has one indexed assignment per Snapshot. Only use that
        # shortcut if no permissions or other filters restrict membership.
        self.single_tag_id = None
        if not self.root_queryset.query.where and not self.queryset.query.is_empty():
            if self.snapshot_scope == {"tag"} or (
                self.snapshot_scope == {"tags__id__exact"} and len(request.GET.getlist("tags__id__exact")) == 1
            ):
                self.single_tag_id = request.GET.get("tag") or request.GET["tags__id__exact"]
        if getattr(request, "_archivebox_search_filter_only", False):
            return
        # Django has already validated permissions, the folder and the filters.
        # A cold media search can touch many manifests before its first match.
        # Send the real sidebar, viewer switcher and search form first. Keep
        # POST, numbered pages and partial search responses synchronous.
        self.defer_viewer = bool(
            (self.snapshot_view_plugin or direct_queryset_page(self.queryset))
            and not self.embedded_changelist
            and isinstance(request, ASGIRequest)
            and request.method == "GET"
            and self.page_num == 1
            and not (self.is_popup or self.show_all or self.list_editable or settings.DEBUG or settings.CUSTOM_TEMPLATES_ENABLED)
            and not request.headers.get("X-ArchiveBox-Search-Fragment")
            and not request.headers.get("X-ArchiveBox-Search-Rows")
            and (not self.query or getattr(request, "_archivebox_search_complete", False))
            and (
                not self.snapshot_view_plugin
                or self.snapshot_views[self.snapshot_view_plugin]["template"].is_relative_to(BUILTIN_PLUGINS_DIR)
            ),
        )
        if self.defer_viewer:
            # ModelAdmin builds selection notes before rendering. The form
            # recomputes its counters with the rows before enabling actions.
            self.result_list = []
            self.result_count = self.full_result_count = 0
            return
        self.load_snapshot_results(request)

    def load_snapshot_results(self, request):
        from django.db import connections
        from archivebox.progressmonitor.collection import snapshot_list_count

        if not self.embedded_changelist and not self.snapshot_view_plugin and request.method == "GET":
            self.external_providers = getattr(request, "_archivebox_providers", {})
            self.external_provider = request.GET.get("external")
            self.external_operator = self.external_providers.get(self.external_provider)
            self.external_query = getattr(request, "_archivebox_external_query", self.query)
            if self.external_provider:
                # Only in-process stream fragments can supply external rows.
                self.page_num = 1
                super().get_results(request)
                self.show_search_index_hint = False
                self.external_rows = getattr(request, "_archivebox_external", ())
                # Only this stream can retain an earlier batch. Unlike local
                # ranked rows, plugin results arrive in append-only order.
                self.retained_rows = getattr(request, "_archivebox_external_offset", 0)
                self.display_result_count = self.retained_rows + len(self.external_rows)
                if self.retained_rows:
                    self.row_cursor = str(self.display_result_count)
                    self.next_page_url = None
                self.result_count_exact = True
                self.result_count_cached = self.pagination_pending = False
                self.snapshot_page_key = self.snapshot_cached_rows = None
                return

        # An expired/in-flight search cannot validate a later page yet. Keep
        # its URL intact while showing provisional rows until the stream settles.
        pending = self.query and request.GET.get("_embedded") != "crawl" and not getattr(request, "_archivebox_search_complete", False)
        if pending and not getattr(request, "_archivebox_search_ranks", None):
            self.page_num = 1
        start = (self.page_num - 1) * self.list_per_page
        size = self.list_max_show_all if self.show_all else self.list_per_page
        queryset_ids = self.queryset.values_list("pk", flat=True)
        root_ids = self.root_queryset.values_list("pk", flat=True)
        streamed_ids = streamed_page_ids(request)
        search_ranks = getattr(request, "_archivebox_search_ranks", None)
        sql_search = getattr(request, "_archivebox_search_sql", False)
        if sql_search and (page := getattr(request, "_archivebox_sql_page", None)) is not None:
            from django_compact_uuid import compact_uuid

            streamed_ids = [compact_uuid(pk) for pk in page]
        scope = self.snapshot_scope
        if self.single_tag_id and "tags__id__exact" in scope:
            # The unique assignment also avoids DISTINCT in Django's related lookup.
            queryset_ids = root_ids.filter(tags__id=self.single_tag_id).order_by(*queryset_ids.query.order_by)

        self.snapshot_page_key = None
        self.snapshot_cached_rows = None
        # A viewer-only folder compiles the same predicate as the dropdown,
        # but leaves q empty. A saved search, sort or limit changes its scope.
        folder = getattr(request, "_archivebox_viewer_folder", None)
        viewer_query = self.snapshot_views[self.snapshot_view_plugin]["query"] if self.snapshot_view_plugin else ""
        if folder:
            unedited = (
                folder.rules == {"viewer": self.snapshot_view_plugin}
                and not self.query
                and set(request.GET) <= {"folder", "folder_label", "p", "o"}
            )
        else:
            unedited = self.query == viewer_query and set(request.GET) <= {"viewer", "q", "p", "o"}
        preset = (
            request.method == "GET"
            and self.snapshot_view_plugin
            and unedited
            and viewer_query.startswith("filetype:")
            and direct_queryset_page(queryset_ids)
            and self.snapshot_views[self.snapshot_view_plugin]["template"].is_relative_to(BUILTIN_PLUGINS_DIR)
            and not (pending or sql_search or search_ranks or streamed_ids is not None)
            and request.headers.get("X-ArchiveBox-Search-Rows") in (None, "0")
            and request.headers.get("X-ArchiveBox-Search-Fragment") in (None, "rows")
        )
        if not self.snapshot_view_plugin and not self.query and not self.show_all and not self.is_popup and size <= 100:
            self.snapshot_page_key = snapshot_list_key(request, queryset_ids.db, start, size, self.list_display, query=queryset_ids.query)
        elif preset and not self.show_all and not self.is_popup and size <= 100:
            key = snapshot_list_key(request, queryset_ids.db, size, query=queryset_ids.query, plugin=self.snapshot_view_plugin)
            if key:
                self.snapshot_page_key = f"{key}:{start}"
        cached = read_snapshot_list(self.snapshot_page_key)

        def read_page(offset, limit):
            if streamed_ids is not None:
                return streamed_ids[offset : offset + limit]
            if sql_search:
                page = self._indexed_scope_page(queryset_ids, root_ids, offset, limit, search=True)
                if page is not None:
                    return page
                return list(queryset_ids[offset : offset + limit])
            cached_page = cached_search_rank_page(request, start=offset, size=limit)
            if cached_page is not None:
                return cached_page
            if search_ranks is not None:
                # Unlike the default rank, an explicit sort must include late
                # hits anywhere in the stream. Do not repeat the whole set in
                # each speculative order-index probe.
                if not pending and len(search_ranks) >= 512:
                    page = self._indexed_scope_page(queryset_ids, root_ids, offset, limit, search=True)
                    if page is not None:
                        return page
                return list(queryset_ids[offset : offset + limit])
            if scope and scope.issubset({"domain", "tag", "folder", "tags__id__exact", *SNAPSHOT_PROVENANCE_SCOPES}):
                page = self._indexed_scope_page(queryset_ids, root_ids, offset, limit)
                if page is not None:
                    return page
            return queryset_page(queryset_ids, base_queryset=root_ids, start=offset, size=limit)

        preview = bool(self.query and not self.show_all and not start and request.headers.get("X-ArchiveBox-Search-Fragment") == "preview")
        page_ids = cached[0] if cached else read_page(0 if self.show_all else start, 2 if preview else size + 1)
        if pending and start and not page_ids:
            # A bookmark can request a page beyond the confirmed matches. Keep
            # displaying the first page until this stream reaches that offset.
            self.page_num = 1
            start = 0
            page_ids = read_page(0, size + 1)
        self.preview_has_more = preview and len(page_ids) > 1
        if self.show_all and len(page_ids) > size:
            self.show_all = False
            size = self.list_per_page
            page_ids = read_page(start, size + 1) if start else page_ids[: size + 1]
        elif self.show_all:
            start = 0
            self.page_num = 1
        observed = start + len(page_ids)
        self.result_count_exact = not self.preview_has_more and len(page_ids) <= size
        count = observed
        if pending and search_ranks is not None:
            # The producer already counted the confirmed IDs. Once settled,
            # only the footer needs a fresh count of live membership.
            count = len(search_ranks)
            self.result_count_exact = False
        # Read the same provider cache on pagination and direct SQL searches,
        # which can bypass the stream. Provisional fragments stay local.
        if self.query and not (pending or preview or self.snapshot_view_plugin or self.embedded_changelist) and request.method == "GET":
            from archivebox.search.backends import external_snapshots

            external = getattr(request, "_archivebox_external", None)
            if external is None:
                external = external_snapshots(request)
            if external:
                if not self.result_count_exact or not page_ids:
                    count = self.queryset.order_by().values("pk").count()
                    self.result_count_exact = True
                self.external_count = len(external)
                self.external_rows = external[max(0, start - count) : max(0, start + size - count)]
        if not page_ids and start and not self.external_rows:
            from django.contrib.admin.options import IncorrectLookupParameters

            raise IncorrectLookupParameters
        # Django validates page numbers before we hydrate the local slice.
        # Only pagination includes external hits. Selection counts stay local.
        self.queryset.query._count_hint = count + self.external_count
        super().get_results(request)
        if self.external_count:
            self.queryset.query._count_hint = self.result_count = count
        # Keep wide snapshot columns and related rows out of the full sort and
        # OFFSET scan, as on the public index. Preserve the selected order while
        # loading only displayed rows, not the lookahead or discarded probes.
        # Cached-search page IDs were already intersected with the changelist
        # scope. Recheck that scope on fetch, without binding every cached ID
        # again just to read the displayed rows.
        # The preset's only extra condition is the file predicate we just
        # evaluated. The plugin fetches matching outputs again for display.
        # Retain the live, authorized base scope on cache hits as well.
        rank_scope = (
            self.root_queryset if preset and request.user.is_superuser else getattr(request, "_archivebox_search_rank_scope", self.queryset)
        )
        if preset and cached:
            # No tag widgets or detail URLs are rebuilt on a hit. Read the
            # current snapshot versions through the authorized queryset.
            rank_scope = rank_scope.prefetch_related(None)
        page_ids = page_ids[:1] if preview else page_ids
        hydration = rank_scope.filter(pk__in=page_ids[:size]).order_by()
        # Membership must still be checked, but the PKs are already bounded.
        setattr(hydration.query, "_candidate_row", True)
        rows = {obj.pk: obj for obj in hydration}
        self.result_list = [rows[pk] for pk in page_ids[:size] if pk in rows]
        # Rank is a presentation attribute only on displayed rows. Keep the
        # database expression as an ordering alias, not a repeated SELECT.
        if search_ranks is not None:
            for obj in self.result_list:
                obj.search_rank = search_ranks[obj.pk.hex]
        elif sql_search and "o" not in request.GET:
            for index, obj in enumerate(self.result_list, start):
                obj.search_rank = index
        summary = None
        estimate = None
        if not self.result_count_exact and not self.queryset.query.where:
            from django_migration_live_progress.progress import approximate_row_counts
            from archivebox.progressmonitor.collection import collection_summary

            # A cold exact count reads the whole index even when a display
            # total is already available. Avoid competing with page reads.
            collection = collection_summary(request.user, refresh=False) if request.user.is_superuser else None
            if collection:
                summary = {"count": collection["snapshots"]}
            else:
                estimate = approximate_row_counts(connections[self.queryset.db]).get(Snapshot._meta.db_table)
        if summary is None and not self.result_count_exact and search_ranks is None:
            # The open page requests its own scoped count. Do not start a second
            # scan in a worker whose result would only appear on a later visit.
            summary = snapshot_list_count(self.queryset, refresh=False)
            if summary is None and estimate is not None:
                summary = {"count": estimate}
        self.pagination_pending = not (self.result_count_exact or pending or preview or self.embedded_changelist)
        self.display_result_count = max(observed, summary["count"]) if summary else count
        self.result_count_cached = summary is not None
        self.set_page_links(has_next=len(page_ids) > size)
        previous = request.headers.get("X-ArchiveBox-Search-Rows")
        self.retained_rows = 0
        if previous and (self.query or self.snapshot_view_plugin) and request.method == "GET" and not self.embedded_changelist:
            self.retained_rows, self.row_cursor = search_row_cursor(self.result_list, previous)
        # Always hydrate through the live scoped queryset. A concurrent edit
        # can remove rows between looking up the page and reading its objects.
        if len(self.result_list) == len(page_ids[:size]):
            self.snapshot_page_ids = page_ids
            if cached and self.snapshot_view_plugin:
                if cached[2] == [obj.modified_at for obj in self.result_list]:
                    self.snapshot_cached_rows = cached[1]
                    return
            elif cached:
                self.snapshot_cached_rows, self.snapshot_cached_filters = cached[1:]
                return
        else:
            self.snapshot_page_key = None
        if not self.snapshot_view_plugin:
            self.attach_archiveresult_summaries(self.result_list[self.retained_rows :], grid=self.snapshot_is_grid_view)


class SnapshotAdminForm(forms.ModelForm):
    """Custom form for Snapshot admin with tag editor widget."""

    url = forms.CharField(label="URL", widget=forms.TextInput)
    tags_editor = forms.CharField(
        label="Tags",
        required=False,
        widget=TagEditorWidget(),
    )
    permissions_config = forms.ChoiceField(
        label="Permissions",
        choices=PERMISSIONS_CHOICES,
        widget=forms.HiddenInput,
        required=False,
    )

    class Meta:
        model = Snapshot
        fields = "__all__"
        widgets = {"title": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The last raw setting can disappear when Share owns PERMISSIONS.
        if "config" in self.fields:
            self.fields["config"].required = False
        if "folder" in self.fields:
            cast(ModelChoiceField, self.fields["folder"]).empty_label = "No folder"
        # A UUID is assigned before insert. Django also builds an unsaved
        # source form when returning a new folder from its related popup.
        if not self.instance._state.adding:
            self.initial["tags_editor"] = ",".join(
                sorted(tag.name for tag in self.instance.tags.all()),
            )
            # Share saves separately. A declared form field survives Django's
            # model-field exclusions and would replay a stale value on Save.
            self.fields.pop("permissions_config", None)

    def clean_crawl(self):
        crawl = self.cleaned_data["crawl"]
        original_crawl_id = self.instance.crawl_id
        if not self.instance._state.adding and original_crawl_id != crawl.pk:
            if not Crawl.objects.filter(pk=original_crawl_id, created_by_id=crawl.created_by_id).exists():
                raise ValidationError("Choose a Crawl with the same owner, or transfer ownership from the Crawl page.")
        return crawl

    def save(self, commit=True):
        instance = super().save(commit=False)
        # An untouched Add Snapshot form inherits from the selected crawl.
        if self.cleaned_data.get("permissions_config"):
            instance.config = {**(instance.config or {}), "PERMISSIONS": self.cleaned_data["permissions_config"]}

        # Handle tags_editor field
        if commit:
            instance.save()
            self.save_m2m()

            # Parse and save tags from tags_editor
            tags_str = self.cleaned_data.get("tags_editor", "")
            tag_names = [name.strip() for name in tags_str.split(",") if name.strip()]
            instance.save_tags(tag_names)

        return instance


class SnapshotAdmin(PermissionsAdminMixin, SearchResultsAdminMixin, ConfigEditorMixin, BaseModelAdmin):
    diagram_lookups = ("crawl__persona_id", "crawl__schedule_id")
    change_list_template = "admin/core/snapshot/change_list.html"
    form = SnapshotAdminForm
    raw_id_fields = ("parent_snapshot",)
    autocomplete_fields = ("crawl",)
    list_select_related = ()

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        tags_str = form.cleaned_data.get("tags_editor", "")
        tag_names = [name.strip() for name in tags_str.split(",") if name.strip()]
        form.instance.save_tags(
            tag_names,
            created_by=request.user if request.user.is_authenticated else None,
        )

    # Public rows use a request-local instance and an explicit list of fields
    # so admin actions and permission controls cannot leak onto the public page.
    public_context: Context | None = None
    public_list_display = (
        "created_at_display",
        "preview_icon",
        "title_str",
        "tags_inline",
        "status_with_progress",
        "files",
        "size_with_stats",
    )
    list_display = ("permissions_badge", *public_list_display)
    list_display_links = ("created_at_display",)
    sort_fields = ("title_str", "created_at", "status", "crawl")
    readonly_fields = (
        "admin_actions",
        "snapshot_summary",
        "tags_badges",
        "imported_timestamp",
        "created_at",
        "modified_at",
        "downloaded_at",
        "output_dir",
        "archiveresults_list",
    )
    search_fields = ("id", "url", "timestamp", "title", "tags__name")
    list_filter = (
        SnapshotDomainListFilter,
        SnapshotFolderListFilter,
        SnapshotPermissionsListFilter,
        SnapshotStatusListFilter,
        SnapshotResultHealthListFilter,
        SnapshotArchiveStateListFilter,
        SnapshotSizeListFilter,
        "created_at",
        "downloaded_at",
        "crawl__created_by",
        TagNameListFilter,
    )

    def get_fieldsets(self, request, obj=None) -> "_FieldsetSpec":
        # The editor already renders the tag pills. Only view-only users need
        # the separate linked badges and the stored visibility field.
        editable = obj is None or self.has_change_permission(request, obj)
        tags = "tags_editor" if editable else "tags_badges"
        folder = ("folder", "permissions_config") if obj is None else "folder"
        if obj is not None and (not editable or "permissions" in self.get_readonly_fields(request, obj)):
            folder = ("folder", "permissions")
        overview = ("status", "retry_at", "crawl")
        if obj and not is_superuser(request):
            # A direct share can expose just one page. Django's read-only
            # foreign keys would still print the hidden parent's name.
            if obj.folder_id and not scoped_records(request.user, Folder.objects.filter(pk=obj.folder_id)).exists():
                folder = "permissions"
            if not self.admin_site.get_model_admin(Crawl).has_view_or_change_permission(request, obj.crawl):
                overview = ("status", "retry_at")
        sections: list[tuple[str | None, "_FieldOpts"]] = [
            ("Snapshot", {"fields": ("title", "url", tags, folder)}),
        ]
        if obj:
            sections.append(("Files", {"fields": ("snapshot_summary", "admin_actions")}))
        sections.extend(
            [
                ("Overview", {"fields": overview}),
                ("Timestamps", {"fields": ("bookmarked_at", "created_at", "downloaded_at", "modified_at")}),
            ],
        )
        if obj and self.admin_site.get_model_admin(ArchiveResult).has_view_or_change_permission(request):
            sections.append(("Archive Results", {"fields": ("archiveresults_list",), "classes": ("wide",)}))
        sections.append(("Config", {"fields": ("config",), "classes": ("wide", "collapse")}))
        if obj and is_superuser(request):
            sections.append(("Output directory", {"fields": ("output_dir",), "classes": ("wide", "collapse")}))
        return self.config_fieldsets(request, tuple(sections))

    def get_admin_toolbar_actions(self, request, obj):
        if not obj or not self.has_change_permission(request, obj):
            return []
        # Submit the selected snapshot directly, without saving unrelated form
        # edits or sending the user to a filtered list to repeat their choice.
        return [
            {
                "label": "Re-Archive",
                "dropdown": True,
                "post_url": reverse("admin:core_snapshot_changelist"),
                "items": [
                    *([{"label": "Snapshot Again", "action": "resnapshot_snapshot"}] if self.has_add_permission(request) else []),
                    {
                        "label": "Retry Failed Extractors",
                        "post_url": reverse("admin:core_snapshot_redo_failed", args=[obj.pk]),
                    },
                    {
                        "label": "Reset & Retry All Extractors",
                        "action": "overwrite_snapshots",
                        "confirm": "Overwrite existing outputs and retry all extractors?",
                    },
                ],
            },
        ]

    ordering = ["-created_at"]
    actions = [
        "move_to_folder",
        "add_tags",
        "remove_tags",
        "crawl_outlinks",
        "crawl_entire_domain",
        "resnapshot_snapshot",
        "update_snapshots",
        "overwrite_snapshots",
        "set_snapshot_permissions",
        "delete_selected",
        "delete_snapshots",
    ]
    inlines = []  # Removed TagInline, using TagEditorWidget instead

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "folder":
            kwargs["widget"] = FolderPicker(destination=True)
            kwargs["queryset"] = Folder.objects.destinations()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    list_per_page = 50

    def action_checkbox(self, obj):
        # Django's fixed action widget needs no per-row template/context build.
        # Keep its field name, attributes, translated label and escaping intact.
        return format_html(
            '<input type="checkbox" name="{}" value="{}" class="action-select" aria-label="{}">',
            ACTION_CHECKBOX_NAME,
            str(obj.pk),
            gettext("Select this object for an action - {}").format(str(obj)),
        )

    @admin.display(description="Date", ordering="created_at")
    def created_at_display(self, obj):
        created_at = timezone.localtime(obj.created_at)
        now = timezone.now()
        minutes_ago = max(0, int((now - obj.created_at).total_seconds() // 60))
        relative_time = "just now" if minutes_ago == 0 else f"{minutes_ago}m ago" if minutes_ago < 60 else f"{minutes_ago // 60}hr ago"
        # These fixed formats repeat on every card. Keep Django's localized
        # meridiem and timezone without parsing three format strings per row.
        formatted = DateFormat(created_at)
        date = created_at.date().isoformat()
        time = f"{formatted.g()}:{formatted.i()} {formatted.A()}"
        permission = ""
        if self.public_context is None:
            permissions = normalize_permissions(obj.__dict__.get("snapshot_permissions", obj.permissions))
            permission_icon, permission_label, _, _ = SNAPSHOT_PERMISSION_META[permissions]
            permission = format_html(
                '<span class="snapshot-row-permission" role="button" tabindex="0" aria-haspopup="dialog" title="{}" aria-label="{}">{}</span>',
                permission_label,
                permission_label,
                permission_icon,
            )
        return format_html(
            '<span class="snapshot-created-at{}">{}'
            '<span class="snapshot-created-at__date">{}</span><span class="snapshot-created-at__time">{}</span>'
            '<span class="snapshot-created-at__relative" title="{}">{}</span></span>',
            " snapshot-created-at--today" if created_at.date() == timezone.localdate(now) else "",
            permission,
            date,
            time,
            f"{date} {time} {formatted.T()}",
            relative_time,
        )

    action_form = SnapshotActionForm
    paginator = AcceleratedPaginator

    save_on_top = True
    show_full_result_count = False

    def get_changelist(self, request, **kwargs):
        return SnapshotChangeList

    def get_ordering(self, request):
        if request.GET.get("o"):
            return []
        folder = SnapshotFolderListFilter.selected_folder(request)
        if folder and folder.is_smart:
            from archivebox.core.smart_folders import RuleQuery

            return RuleQuery.ordering(folder)
        return super().get_ordering(request)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        self = copy(self)
        self.request = request
        return super().changeform_view(request, object_id, form_url, extra_context)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        self.request = request
        context["CONFIG"] = request.archivebox_config
        if obj:
            context["snapshot_favicon"] = self.url_favicon(obj)
        if obj and obj.status in {
            Snapshot.StatusChoices.QUEUED,
            Snapshot.StatusChoices.STARTED,
            Snapshot.StatusChoices.PAUSED,
        }:
            context["progress_auto_expand"] = True
            context["progress_endpoint"] = progress_endpoint("snapshot", obj.id)
        context.update(GLOBAL_CONTEXT)
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def render_embedded_changelist(self, request, scoped_params):
        snapshot_changelist = reverse("admin:core_snapshot_changelist")
        params = request.GET.copy()
        for key, value in scoped_params.items():
            params[key] = value
        params.pop("_embedded", None)
        full_url = f"{snapshot_changelist}?{params.urlencode()}"
        changelist_request = copy(request)
        changelist_request.method = "GET"
        changelist_request.path = snapshot_changelist
        changelist_request.GET = params.copy()
        changelist_request.GET.update({"_embedded": "crawl", "per_page": params.get("per_page", "200")})
        changelist_request.POST = request.POST.copy()
        changelist_request.POST.clear()
        response = self.changelist_view(changelist_request, extra_context={"embedded_changelist": True})
        return mark_safe(
            render_to_string(
                "admin/core/snapshot/embedded_changelist.html",
                {
                    **response.context_data,
                    "snapshot_changelist_url": full_url,
                    "changelist_form_action": f"{snapshot_changelist}?{changelist_request.GET.urlencode()}",
                },
                request=request,
            ),
        )

    @timed_admin_view
    def changelist_view(self, request, extra_context=None):
        # Django shares ModelAdmin instances; deferred rendering must keep its own request.
        self = copy(self)
        self.request = request
        saved_list_per_page = self.list_per_page
        embedded_changelist = request.GET.get("_embedded") == "crawl"
        if request.method == "GET" and not embedded_changelist and request.user.is_staff:
            from archivebox.search.backends import external_query, external_search_providers

            providers = request._archivebox_providers = external_search_providers(request)
            provider = request.GET.get("external")
            # Resolve bookmarked filters before Django starts its local search.
            # Quoted phrases may mention an operator as ordinary text.
            if provider and provider not in providers:
                query = request.GET.copy()
                query.pop("external")
                return redirect(f"{request.path}?{query.urlencode()}")
            try:
                selected, _, request._archivebox_external_query = external_query(request.GET.get("q", ""), providers)
            except ValueError:
                # The search stream owns inline syntax errors.
                selected = None
            if selected and not provider:
                query = request.GET.copy()
                query["external"] = selected
                query.pop("p", None)
                return redirect(f"{request.path}?{query.urlencode()}")
        if not embedded_changelist and request.method == "GET" and "q" not in request.GET:
            view = get_snapshot_list_views().get(request.GET.get("viewer", ""), {})
            if (default_query := view.get("query")) and not (
                (folder := SnapshotFolderListFilter.selected_folder(request)) and (folder.rules or {}).get("viewer")
            ):
                query = request.GET.copy()
                query["q"] = default_query
                query.pop("search_mode", None)
                query.pop("p", None)
                return redirect(f"{request.path}?{query.urlencode()}")
        if embedded_changelist:
            try:
                requested_per_page = int(request.GET.get("per_page", "200"))
            except ValueError:
                requested_per_page = 200
            setattr(self, "list_per_page", min(max(200, requested_per_page), 500))
        else:
            setattr(self, "list_per_page", request.archivebox_config.SNAPSHOTS_PER_PAGE)
        if request.method == "GET" and request.headers.get("X-ArchiveBox-Search-Fragment") == "pagination":
            if not self.has_view_or_change_permission(request):
                raise PermissionDenied
            # Rebuild the same authorized filters without reading rows, sidebar,
            # previews or action forms. Only the footer needs the aggregate.
            from django.contrib.admin.options import IncorrectLookupParameters

            request._archivebox_search_filter_only = True
            try:
                cl = cast(SnapshotChangeList, self.get_changelist_instance(request))
                queryset = cl.queryset
                if cl.single_tag_id:
                    from archivebox.core.models import SnapshotTag

                    queryset = SnapshotTag.objects.using(queryset.db).filter(tag_id=cl.single_tag_id)
                total = queryset_page_count(queryset)
                if total is None:
                    return HttpResponse(status=204, headers={"Cache-Control": "no-store"})
                cl.display_result_count = total
                cl.result_count_exact = True
                cl.result_count_cached = False
                cl.set_page_links(has_next=cl.page_num * cl.list_per_page < cl.display_result_count)
            except (IncorrectLookupParameters, InvalidPage) as exc:
                raise Http404 from exc
            response = render(request, "admin/core/snapshot/pagination.html", {"cl": cl})
            patch_vary_headers(response, ("X-ArchiveBox-Search-Fragment",))
            return response
        extra_context = extra_context or {}
        extra_context["embedded_changelist"] = embedded_changelist
        extra_context["CONFIG"] = request.archivebox_config
        search_fragment = bool(
            request.method == "GET"
            and not embedded_changelist
            and (
                request.GET.get("q")
                or request.GET.get("external")
                or (request.GET.get("folder") and request.headers.get("X-ArchiveBox-Search-Fragment") == "rows" and request.GET.get("p"))
            )
            and request.headers.get("X-ArchiveBox-Search-Rows"),
        )
        # Streamed results replace only #content-main. The live sidebar retains
        # its expanded folders, pagination and export menus across submissions.
        if not search_fragment:
            from archivebox.core.sidebar import OBJECT_SIDEBAR_MODES, sidebar_context
            from archivebox.core.static_asset_build import has_snapshot_list_assets

            extra_context["snapshot_list_assets"] = not embedded_changelist and not self.list_editable and has_snapshot_list_assets()
            extra_context["selected_folder"] = request.GET.get("folder", "")
            # Object modes use their own bounded sidebar query, not the folder tree.
            folder_tree = (
                None
                if not embedded_changelist and request.GET.get("sidebar") in OBJECT_SIDEBAR_MODES and not extra_context["selected_folder"]
                else Folder.tree(folders=scoped_records(request.user, Folder.objects.all()))
            )
            extra_context["folder_tree"] = folder_tree or []
            if not embedded_changelist:
                extra_context.update(sidebar_context(request, folder_tree=folder_tree))
            selected = next((folder for folder in extra_context["folder_tree"] if str(folder.pk) == extra_context["selected_folder"]), None)
            folders_by_id = {folder.pk: folder for folder in extra_context["folder_tree"]}
            # The picker, both Django ordering passes and the smart folder
            # compiler need the very same tree the sidebar just read.
            if folder_tree is not None:
                request._archivebox_folders_by_id = folders_by_id
            breadcrumbs = []
            while selected:
                breadcrumbs.append(selected)
                selected = folders_by_id.get(selected.parent_id)
            extra_context["folder_breadcrumbs"] = list(reversed(breadcrumbs))
        extra_context["search_fragment"] = search_fragment
        if search_fragment:
            # Render the inherited changelist content (including custom
            # object-tools blocks) without the enclosing admin document.
            extra_context["changelist_base_template"] = "admin/core/snapshot/search_fragment.html"
        extra_context["list_export_urls"] = build_snapshot_export_urls(request.GET, request=request)
        try:
            try:
                response = super().changelist_view(request, extra_context | GLOBAL_CONTEXT)
                patch_vary_headers(
                    response,
                    (
                        "X-ArchiveBox-Search-Rows",
                        "X-ArchiveBox-Search-Generation",
                        "X-ArchiveBox-Search-Page",
                        "X-ArchiveBox-Search-Fragment",
                    ),
                )
                cl = (getattr(response, "context_data", None) or {}).get("cl")
                if (
                    cl
                    and cl.snapshot_view_plugin
                    and search_fragment
                    and cl.page_num > 1
                    and request.headers.get("X-ArchiveBox-Search-Rows") == "0"
                    and request.headers.get("X-ArchiveBox-Search-Fragment") == "rows"
                ):
                    # Infinite scroll consumes only the row container and next
                    # link. Keep the current form, filters and playing audio.
                    response.context_data["additions"] = cl
                    response.template_name = "admin/core/snapshot/search_rows.html"
                    response["X-ArchiveBox-Search-Rows"] = cl.row_cursor
                    return response
                if cl and not embedded_changelist and not getattr(cl, "retained_rows", 0):
                    from archivebox.core.sidebar import sidebar_search_placeholder

                    cl.search_placeholder = sidebar_search_placeholder(
                        request,
                        entries=extra_context.get("sidebar_entries", ()),
                        folder_tree=extra_context.get("folder_tree"),
                    )
                if cl and getattr(cl, "preview_has_more", False):
                    response["X-ArchiveBox-Search-More-Rows"] = "1"
                if cl and hasattr(cl, "row_cursor"):
                    # Rank appends to this page. Explicit column sorts can move
                    # a later hit above an existing row, even on a full page.
                    if cl.next_page_url and not cl.preview_has_more and not cl.show_all and "o" not in request.GET:
                        if str(cl.page_num) == request.GET.get("p", "1"):
                            response["X-ArchiveBox-Search-Page-Filled"] = "1"
                    response["X-ArchiveBox-Search-Rows"] = cl.row_cursor
                    if cl.retained_rows:
                        # Actions and pagination use the entire page. Only the
                        # table/grid renderer receives the newly arrived suffix.
                        additions = copy(cl)
                        additions.result_list = cl.result_list[cl.retained_rows :]
                        response.context_data["additions"] = additions
                        response.template_name = "admin/core/snapshot/search_rows.html"
                        response["X-ArchiveBox-Search-Retained"] = str(cl.retained_rows)
                return response
            except IncompleteSearch:
                return HttpResponseBadRequest("Search did not finish. The action was cancelled.")
            except Exception as e:
                self.message_user(request, f"Error occurred while loading the page: {str(e)} {request.GET} {request.POST}")
                return super().changelist_view(request, GLOBAL_CONTEXT)
        finally:
            setattr(self, "list_per_page", saved_list_per_page)

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        actions = super().get_actions(request, action_location=action_location)
        if not actions:
            return {}
        # Keep the old action endpoint for callers, while the UI uses Django's
        # normal confirmation before queueing native filesystem deletion.
        if request.POST.get("action") != "delete_snapshots":
            actions.pop("delete_snapshots", None)
        return actions

    def lookup_allowed(self, lookup, value, request=None):
        if lookup in {"crawl__id__exact", "crawl_id__exact", "crawl_id"}:
            return True
        if lookup in {"tags__id__exact", "tags__id__in"}:
            # Tag and Domains links preserve tag-ID filters, not other relation lookups.
            tag_ids = value.split(",") if lookup == "tags__id__in" else (value,)
            return all(tag_id.isascii() and tag_id.isdecimal() for tag_id in tag_ids)
        return super().lookup_allowed(lookup, value, request=cast(HttpRequest, request))

    def get_snapshot_view_url(self, obj: Snapshot) -> str:
        # Preview, title and every file pile point to the same request host.
        urls = self.request.__dict__.setdefault("_archivebox_snapshot_urls", {})
        if obj.archive_path_from_db not in urls:
            urls[obj.archive_path_from_db] = build_snapshot_detail_url(obj, request=self.request)
        return urls[obj.archive_path_from_db]

    def get_snapshot_files_url(self, obj: Snapshot) -> str:
        request = self.request
        return build_snapshot_files_url(str(obj.id), request=request, config=request.archivebox_config)

    def get_snapshot_zip_url(self, obj: Snapshot) -> str:
        request = self.request
        return build_snapshot_zip_url(str(obj.id), request=request, config=request.archivebox_config)

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path("export.<str:format>", self.export_view, name="core_snapshot_export"),
            path("export-jobs/<str:process_id>/", self.export_job_view, name="core_snapshot_export_job"),
            path(
                "export-jobs/<str:process_id>/download/",
                self.export_job_view,
                {"action": "download"},
                name="core_snapshot_export_download",
            ),
            path("export-jobs/<str:process_id>/cancel/", self.export_job_view, {"action": "cancel"}, name="core_snapshot_export_cancel"),
            path("export-jobs/<str:process_id>/next/", self.export_job_view, {"action": "next"}, name="core_snapshot_export_next"),
            path("grid/", self.admin_site.admin_view(self.grid_view), name="grid"),
            path("search-stream/", self.admin_site.admin_view(self.search_stream_view), name="core_snapshot_search_stream"),
            path("<str:object_id>/preview/", self.admin_site.admin_view(self.preview_view), name="core_snapshot_preview"),
            # Paper titles can contain literal line breaks. Django's path
            # converter uses .+ and cannot reverse those saved filenames.
            re_path(
                r"^(?P<object_id>[^/]+)/preview/(?P<plugin>[^/]+)/(?P<filename>[\s\S]+)\Z",
                self.admin_site.admin_view(self.preview_view, cacheable=True),
                name="core_snapshot_preview",
            ),
            path("<path:object_id>/redo-failed/", self.admin_site.admin_view(self.redo_failed_view), name="core_snapshot_redo_failed"),
        ]
        return custom_urls + urls

    def export_view(self, request, format="rss"):
        from archivebox.core.exports import snapshot_export_view

        return snapshot_export_view(request, format=format)

    def export_job_view(self, request, process_id, action="status"):
        from archivebox.core.exports import snapshot_export_job_view

        return snapshot_export_job_view(request, process_id, action=action)

    @admin.action(description="Move to folder", permissions=["change"])
    def move_to_folder(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        folder_id = request.POST.get("folder_destination")
        if not request.user.is_superuser:
            queryset = queryset.filter(personal_snapshots(request.user))
        folder = get_object_or_404(scoped_records(request.user, Folder.objects.all(), "change"), pk=folder_id) if folder_id else None
        count = Folder.move_snapshots(queryset, folder.pk if folder else None)
        self.message_user(request, f"Moved {count} snapshot(s) to {folder.name if folder else 'No folder'}.")

    def preview_view(self, request, object_id, plugin=None, filename=None):
        """Serve a saved image or card metadata from the authenticated admin origin."""

        # Modern storage paths use the crawl owner's username. Loading the
        # whole crawl here would reread every seed URL for every thumbnail.
        snapshots = Snapshot.objects.select_related("crawl__created_by").only(
            "id",
            "url",
            "reversed_domain",
            "timestamp",
            "created_at",
            "modified_at",
            "bookmarked_at",
            "fs_version",
            "status",
            "permissions",
            "crawl__created_by__username",
        )
        snapshot = get_object_or_404(scoped_records(request.user, snapshots), pk=object_id)
        if not self.has_view_or_change_permission(request, snapshot):
            raise PermissionDenied
        from archivebox.misc.db import is_postgres
        from archivebox.progressmonitor.frames import request_frame

        if plugin is None:
            import base64

            if snapshot.status != Snapshot.StatusChoices.STARTED:
                raise Http404("Snapshot preview unavailable")
            if request.GET.get("favicon") == "1":
                # The live capture has no icon yet. Look only at accessible
                # captures of the same host and port, never the live site.
                if snapshot.reversed_domain:
                    candidates = Snapshot.objects.filter(reversed_domain=snapshot.reversed_domain, status=Snapshot.StatusChoices.SEALED)
                    ids = scoped_records(request.user, candidates).order_by("-pk").values("pk")[:16]
                    icon = favicon_results().filter(snapshot_id__in=ids).order_by("-pk").first()
                    if icon and (path := icon.embed_path()):
                        return redirect(
                            reverse(
                                "admin:core_snapshot_preview",
                                args=(icon.snapshot_id, icon.plugin, path.removeprefix(f"{icon.plugin}/")),
                                query={"thumbnail": 1, "v": str(icon.id)},
                            ),
                        )
                return HttpResponse(status=204)
            # A live tab can belong to another node. Only screencast workers
            # subscribe to frame requests. Ordinary card URLs refer to a
            # specific cover already found in this node's thumbnail cache.
            if "after" in request.GET and is_postgres():
                data = request_frame(snapshot.crawl_id, snapshot.pk, "cover")
            else:
                _, _, cover = snapshot.live_preview
                data = base64.b64decode(cover.partition(",")[2]) if cover.startswith("data:image/jpeg;base64,") else None
            if not data:
                # Pages without a cover are normal during tab setup. Don't
                # log a missing archive file for each of those probes.
                if "after" in request.GET:
                    return HttpResponse(status=204, headers={"Cache-Control": "no-store"})
                raise Http404("Snapshot preview unavailable")
            return HttpResponse(data, content_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
        if request.GET.get("metadata") == "1":
            from archivebox.core.list_results_util import snapshot_preview_metadata_response

            return snapshot_preview_metadata_response(request, snapshot, plugin, filename)
        results = (
            snapshot.archiveresult_set.filter(plugin=plugin, status=ArchiveResult.StatusChoices.SUCCEEDED)
            .only("plugin", "output_files", "output_str")
            .order_by("id")
        )
        from archivebox.plugins.discovery import (
            get_plugin_default_output_path,
            get_plugin_name,
            get_screenshot_filenames,
            get_snapshot_role_names,
        )

        # Honor exact requests before trying the current screenshot format.
        filenames = [filename]
        if get_plugin_default_output_path(plugin) == f"{plugin}/{filename}":
            filenames.extend(name for name in get_screenshot_filenames(plugin) if name != filename)
        paths = {}
        for result in results:
            try:
                manifest = result.output_file_map()
                if not manifest:
                    # Legacy captures can have a saved image path and no manifest.
                    primary = result.embed_path_db(manifest)
                    if primary and primary.removeprefix(f"{plugin}/") in filenames:
                        paths.setdefault(primary.removeprefix(f"{plugin}/"), primary)
                else:
                    for name in filenames:
                        if path := result.output_file_path(name, output_file_map=manifest):
                            paths.setdefault(name, path)
            except (TypeError, ValueError, OverflowError):
                continue
        request.archivebox_cache_policy = "private"
        request.archivebox_snapshot = snapshot
        root = snapshot.output_dir
        thumbnail = request.GET.get("thumbnail") == "1" and request.method == "GET" and not request.headers.get("Range")
        for name in filenames:
            if not (output_path := paths.get(name)):
                continue
            try:
                response = None
                if thumbnail:
                    from archivebox.misc.serve_static import screenshot_thumbnail

                    response = screenshot_thumbnail(request, output_path, root)
                if response is None:
                    response = serve_static_with_byterange_support(request, output_path, document_root=root)
                break
            except Http404:
                # During capture the DB result can precede shared storage.
                # Ask the owning runner only for a declared preview, after
                # the same permission and manifest checks as a local hit.
                is_favicon = plugin in get_snapshot_role_names("list_icon") and get_plugin_default_output_path(plugin) == f"{plugin}/{name}"
                if (
                    thumbnail
                    and snapshot.status == Snapshot.StatusChoices.STARTED
                    and (is_favicon or (plugin == get_plugin_name(plugin) and name in get_screenshot_filenames(plugin)))
                ):
                    if name and is_postgres() and (data := request_frame(snapshot.crawl_id, snapshot.pk, name)):
                        from archivebox.misc.serve_static import favicon_content_type

                        response = HttpResponse(data, content_type=favicon_content_type(data) if is_favicon else "image/jpeg")
                        break
                continue
        else:
            raise Http404("Snapshot image does not exist")
        if response.status_code != 304 and not response.headers.get("Content-Type", "").lower().startswith("image/"):
            raise Http404("Snapshot preview is not an image")
        if response.headers.get("Content-Type", "").startswith("image/svg+xml"):
            # Render captured SVG as an image, but never as a standalone
            # document when someone opens the preview on the admin origin.
            response.headers["Content-Disposition"] = "attachment"
        response.headers["Vary"] = "Cookie"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def search_stream_view(self, request):
        return snapshot_search_stream_view(request, model_admin=self)

    @admin.action(description="Permissions ▾", permissions=["change"])
    def set_snapshot_permissions(self, request, queryset):
        return self.set_bulk_visibility(request, queryset, self.update_snapshot_permissions)

    def update_snapshot_permissions(self, queryset, permissions):
        now = timezone.now()
        updated = 0
        batch = []
        snapshots = queryset.select_related(None).only("id", "config", "url").prefetch_related(None)
        # Finish each SELECT before resolving destinations for the batch.
        for snapshot in snapshots.order_by("pk").paged_iterator(chunk_size=500):
            config = dict(snapshot.config or {})
            config["PERMISSIONS"] = permissions
            snapshot.config = config
            snapshot.modified_at = now
            batch.append(snapshot)
            if len(batch) >= 500:
                Snapshot.objects.bulk_update(batch, ["config", "modified_at"], batch_size=500)
                updated += len(batch)
                batch.clear()
        if batch:
            Snapshot.objects.bulk_update(batch, ["config", "modified_at"], batch_size=500)
            updated += len(batch)
        return updated

    def redo_failed_view(self, request, object_id):
        snapshot = get_object_or_404(Snapshot, pk=object_id)

        if not self.has_change_permission(request, snapshot):
            raise PermissionDenied
        if request.method == "POST":
            if snapshot.retry_failed_archiveresults():
                messages.success(request, "Queued this snapshot for full re-archive.")
            else:
                messages.info(
                    request,
                    "No failed extractors were found on this snapshot.",
                )

        return redirect(snapshot.admin_change_url)

    def get_queryset(self, request):
        self.request = request
        ordering_fields = self._get_ordering_fields(request)
        needs_files_sort = "files" in ordering_fields
        needs_tags_sort = "tags_inline" in ordering_fields
        route_name = request.resolver_match.url_name
        is_change_view = route_name == "core_snapshot_change"
        if is_change_view:
            prefetches = [
                "tags",
                Prefetch(
                    "archiveresult_set",
                    queryset=ArchiveResult.objects.only(
                        "id",
                        "snapshot_id",
                        "modified_at",
                        "plugin",
                        "status",
                        "output_size",
                        "output_str",
                        "output_files",
                    ),
                ),
            ]
        else:
            prefetches = [
                # The table and grid only display tag IDs and names, so fetching
                # ownership and converting timestamps would add work per pill.
                Prefetch("tags", queryset=Tag.objects.only("id", "name")),
                Prefetch(
                    "crawl",
                    queryset=Crawl.objects.select_related("created_by").only(
                        "id",
                        "created_by_id",
                        "created_by__id",
                        "created_by__username",
                    ),
                ),
            ]

        provenance = request.GET if route_name in {"core_snapshot_changelist", "grid", "core_snapshot_search_stream"} else {}

        require_snapshot_provenance_permissions(provenance, user=request.user, request=request)
        qs = super().get_queryset(request)
        try:
            qs = apply_snapshot_filters(
                qs,
                site_scopes=request.GET.getlist("site_scope"),
                domain_search=request.GET.get("domain_search"),
                provenance=provenance,
            )
        except (ValueError, ValidationError):
            qs = qs.none()
        if is_change_view:
            qs = qs.select_related("crawl__created_by").defer("notes")
        else:
            qs = qs.only(
                "id",
                "created_at",
                "modified_at",
                "url",
                "timestamp",
                "bookmarked_at",
                "downloaded_at",
                "crawl_id",
                "title",
                "status",
                "retry_at",
                "fs_version",
                "output_size",
                "permissions",
            )
        qs = qs.prefetch_related(*prefetches)
        if needs_files_sort:
            qs = qs.annotate(
                ar_succeeded_count=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.SUCCEEDED),
            )
        if needs_tags_sort:
            from django.db.models import OuterRef, Subquery, Value
            from archivebox.core.models import SnapshotTag

            # A unique snapshot/tag pair contributes exactly once. Count on
            # the membership index without joining and grouping wide snapshots
            # or multiplying links when the sidebar also filters by tag.
            # As in ArchiveResult.snapshot_count_subquery, one scalar COUNT
            # produces zero for an empty index range without a GROUP BY.
            links = SnapshotTag.objects.filter(snapshot_id=OuterRef("pk")).order_by().values(_group=Value(1))
            qs = qs.annotate(tag_count=Subquery(links.annotate(total=Count("*")).values("total")))

        return qs

    @admin.display(description="Imported Timestamp")
    def imported_timestamp(self, obj):
        context = RequestContext(
            self.request,
            {
                "bookmarked_date": obj.bookmarked_at,
                "timestamp": obj.timestamp,
            },
        )

        html = Template("""{{bookmarked_date}} (<code>{{timestamp}}</code>)""")
        return mark_safe(html.render(context))

    @admin.display(description="")
    def admin_actions(self, obj):
        return mark_safe(
            render_to_string(
                "admin/core/snapshot/change_actions.html",
                {
                    "snapshot": obj,
                    "view_url": self.get_snapshot_view_url(obj),
                    "files_url": self.get_snapshot_files_url(obj),
                    "zip_url": self.get_snapshot_zip_url(obj),
                },
            ),
        )

    def status_info(self, obj):
        request = self.request
        config = request.archivebox_config
        favicon_url = build_snapshot_role_output_url(
            obj,
            "list_icon",
            request=request,
            config=config,
            fallback_to_default=True,
        )
        return format_html(
            """
            Archived: {} ({} files {}) &nbsp; &nbsp;
            Favicon: <img src="{}" style="height: 20px"/> &nbsp; &nbsp;
            Extension: {} &nbsp; &nbsp;
            """,
            "✅" if obj.is_archived else "❌",
            obj.num_outputs,
            self.size(obj) or "0kb",
            favicon_url,
            obj.extension or "-",
        )

    @admin.display(description="Archive Results")
    def archiveresults_list(self, obj):
        request = self.request
        if not request.user.is_superuser:
            # The inline table includes machine paths and process commands.
            # Delegated users have the same results via their scoped list.
            return format_html(
                '<a href="{}?snapshot__id__exact={}">Archive Results</a>',
                reverse("admin:core_archiveresult_changelist"),
                obj.pk,
            )
        return render_archiveresults_list(
            obj.archiveresult_set.all(),
            config=request.archivebox_config,
            can_delete=request.user.is_superuser,
        )

    @admin.display(
        description="Title",
        ordering="title",
    )
    def title_str(self, obj):
        title_raw = (obj.title or "").strip()
        url_raw = (obj.url or "").strip()
        title_normalized = title_raw.lower()
        url_normalized = url_raw.lower()
        show_title = bool(title_raw) and title_normalized != "pending..." and title_normalized != url_normalized
        css_class = "fetched" if show_title else "pending"

        detail_url = self.get_snapshot_view_url(obj)
        title_html = ""
        if show_title:
            title_html = format_html(
                '<a href="{}" class="snapshot-title" title="{}"><b class="status-{}">{}</b></a>',
                detail_url,
                urldecode(htmldecode(title_raw)),
                css_class,
                urldecode(htmldecode(title_raw)),
            )

        else:
            # Untitled documents still need a readable primary link in compact rows.
            # Keep the full URL below it for disambiguation, without inventing a title.
            try:
                parsed_url = urlsplit(url_raw)
                fallback = urldecode(parsed_url.path.rstrip("/").rsplit("/", 1)[-1]) or parsed_url.hostname or url_raw
            except ValueError:
                # Legacy rows can contain malformed netlocs; rendering must not 500.
                fallback = url_raw
            title_html = format_html(
                '<a class="snapshot-title-fallback" href="{}" title="{}"><b>{}</b></a>',
                detail_url,
                url_raw,
                fallback,
            )

        favicon = self._get_favicon_data(obj) or {}
        favicon_html = ""
        if favicon.get("url"):
            if self.public_context is None:
                favicon_html = format_html(
                    '<img class="snapshot-url-favicon" src="{}" alt="" loading="lazy" decoding="async" onerror="this.hidden=true">',
                    favicon["url"],
                )
            else:
                # Keep public media inert until the row enters the viewport.
                # A noscript image in a parsed search fragment loads twice.
                image = format_html(
                    '<img src="{}" data-fallbacks="{}" onerror="nextPublicSnapshotPreview(this)" '
                    'class="link-favicon" alt="" decoding="async" loading="lazy">',
                    favicon["url"],
                    favicon["fallbacks"],
                )
                fallback = "" if self.public_context.get("search_fragment") else format_html("<noscript>{}</noscript>", image)
                favicon_html = format_html(
                    '<span class="snapshot-favicon-slot" aria-hidden="true"><template data-public-snapshot-media>{}</template>{}</span>',
                    image,
                    fallback,
                )
        return format_html(
            '<a class="snapshot-title-detail-hitbox" href="{}" aria-label="Open snapshot details"></a>'
            "{}"
            '<div class="snapshot-title-url">'
            '<a class="snapshot-original-url snapshot-url" href="{}" data-original-url="{}"{}>{}<code style="user-select: all;">{}</code></a>'
            "</div>",
            detail_url,
            title_html,
            (url_raw or obj.url) if show_title or self.public_context is not None else detail_url,
            url_raw or obj.url,
            mark_safe(' target="_blank" rel="noopener noreferrer"') if self.public_context is not None else "",
            favicon_html,
            snapshot_url_text(url_raw or obj.url),
        )

    @admin.display(description="Tags", ordering="tag_count")
    def tags_inline(self, obj):
        if self.public_context is not None:
            # The editor links tags to the admin. Public rows only need the
            # names loaded with the page, including tags containing commas.
            pills = "".join(
                f'<span class="tag-pill snapshot-tag" style="{tag_color_style(name)}" title="{escape(name)}">'
                f'<span class="tag-link">{escape(name)}</span></span>'
                for name in obj._public_tags
            )
            return mark_safe(
                '<span class="tags-inline-editor tags-inline-editor--compact"><span class="tag-editor-inline readonly">'
                f'<span class="tag-pills-inline">{pills}</span></span></span>',
            )
        widget = InlineTagEditorWidget(snapshot_id=str(obj.pk), editable=True)
        tags = self._get_prefetched_tags(obj)
        tags_html = widget.render(
            name=f"tags_inline_{obj.pk}",
            value=tags if tags is not None else obj.tags.all(),
            attrs={"id": f"tags_inline_{obj.pk}"},
        )
        return format_html('<span class="tags-inline-editor tags-inline-editor--compact">{}</span>', tags_html)

    @admin.display(description="Tags")
    def tags_badges(self, obj):
        widget = InlineTagEditorWidget(snapshot_id=str(obj.pk), editable=False)
        tags = self._get_prefetched_tags(obj)
        tags_html = widget.render(
            name=f"tags_readonly_{obj.pk}",
            value=tags if tags is not None else obj.tags.all(),
            attrs={"id": f"tags_readonly_{obj.pk}"},
        )
        return mark_safe(f'<span class="tags-inline-editor">{tags_html}</span>')

    def _get_favicon_data(self, obj):
        results = self._get_prefetched_results(obj)
        if results is None:
            results = favicon_results().filter(snapshot_id=obj.pk)
        return snapshot_favicon_data(obj.pk, results, request=self.request, url=obj.url)

    def _render_thumbnail(self, obj, width="100px", height="100px"):
        return snapshot_thumbnail(
            Context({"request": self.request, "CONFIG": self.request.archivebox_config}),
            obj,
            admin=True,
            width=width,
            height=height,
        )

    @admin.display(description="", empty_value="")
    def url_favicon(self, obj):
        favicon = self._get_favicon_data(obj)
        if not favicon:
            return ""

        favicon_url = favicon.get("url") or ""
        if not favicon_url:
            return ""
        fallback_list = favicon.get("fallbacks") or ""
        onerror_js = (
            "this.dataset.fallbacks && this.dataset.fallbacks.length ? "
            "(this.src=this.dataset.fallbacks.split(',').shift(), "
            "this.dataset.fallbacks=this.dataset.fallbacks.split(',').slice(1).join(',')) : "
            "this.closest('a') && this.closest('a').remove()"
        )

        return format_html(
            '<a href="{}" title="Open favicon" style="display:inline-flex; align-items:center; justify-content:center; width:32px; height:32px;">'
            '<img src="{}" alt="Favicon" decoding="async" loading="lazy" onerror="{}" data-fallbacks="{}" '
            'style="display:block; width:24px; height:24px; border-radius:6px; border:1px solid light-dark(#e2e8f0, var(--line)); background:var(--paper); object-fit:contain; padding:2px;">'
            "</a>",
            favicon_url,
            favicon_url,
            onerror_js,
            fallback_list,
        )

    @admin.display(description="Preview", empty_value="")
    def preview_icon(self, obj):
        # Admin images use the authenticated preview endpoint. Public cards
        # stay sandboxed on their snapshot origin, including in search results.
        preview = (
            snapshot_thumbnail(self.public_context, obj, height="38px", defer_preview=True)
            if self.public_context is not None
            else self._render_thumbnail(obj, height="38px")
        )
        return format_html(
            '<a href="{}" title="Open snapshot details" aria-label="Open archived snapshot: {}">{}</a>',
            self.get_snapshot_view_url(obj),
            # Older rows store HTML entities. Decode just as title_str does
            # before format_html escapes the accessible label for this page.
            urldecode(htmldecode(obj.title)) if obj.title else obj.url,
            preview,
        )

    @staticmethod
    def _sealed_output_status(obj, *, has_results, failed):
        if failed:
            return gettext("{count} failed").format(count=failed), gettext(
                "One or more extractors failed. There is no archived content to display.",
            )
        if not has_results and obj.downloaded_at is None:
            return gettext("No capture"), gettext("No capture was recorded for this snapshot.")
        return gettext("No outputs"), gettext("No archive outputs.")

    @admin.display(description=" ", empty_value="")
    def snapshot_summary(self, obj):
        results = self._get_prefetched_results(obj)
        if results:
            files, unattributed_bytes = ArchiveResult.recorded_output_sizes(result for result in results if result.output_size)
            archive_size = sum(files.values()) + unattributed_bytes
        else:
            archive_size = obj.output_size or 0
        sealed = obj.status == obj.StatusChoices.SEALED
        size_txt = printable_filesize(archive_size) if archive_size else "—" if sealed else "pending"
        status_html = ""
        if sealed and not archive_size and not any(result.status == ArchiveResult.StatusChoices.SUCCEEDED for result in results or ()):
            failed = sum(result.status == ArchiveResult.StatusChoices.FAILED for result in results or ())
            _, message = self._sealed_output_status(obj, has_results=bool(results), failed=failed)
            status_html = format_html('<div class="snapshot-capture-status">{}</div>', message)
        return format_html(
            '<a class="archivebox-snapshot-summary-preview" href="{}" title="View Snapshot">{}</a>'
            '<div class="archivebox-snapshot-summary-meta"><span class="status-badge {}">{}</span><strong>{}</strong></div>{}',
            self.get_snapshot_view_url(obj),
            self._render_thumbnail(obj, width="100%", height="190px"),
            obj.status,
            obj.get_status_display(),
            size_txt,
            status_html,
        )

    @admin.display(
        description="Files Saved",
        ordering="ar_succeeded_count",
        empty_value="",
    )
    def files(self, obj):
        results = self._get_prefetched_results(obj)
        if results is None:
            results = load_snapshot_list_results([obj])[obj.pk].results

        plugins_with_output: dict[str, ArchiveResult | ListResult] = {}
        for result in results:
            if result.status != ArchiveResult.StatusChoices.SUCCEEDED:
                continue
            # Legacy results can have saved files without a stored byte count.
            # The anchor checks below establish availability from the manifest
            # or legacy output path without reading the archive filesystem.
            # A later report may be empty. Leave earlier usable captures
            # eligible without resolving every single-result plugin twice.
            if previous := plugins_with_output.get(result.plugin):
                if isinstance(previous, ArchiveResult):
                    if previous.embed_path():
                        continue
                elif previous.icon_anchor():
                    continue
            plugins_with_output[result.plugin] = result

        if not plugins_with_output:
            return ""

        icons_by_group: dict[str, list[str | tuple[str, str]]] = {group_id: [] for group_id, _ in OUTPUT_GROUPS}
        request = self.request
        detail_url = escape(self.get_snapshot_view_url(obj))
        icon_metadata = request.__dict__.setdefault("_archivebox_file_icon_metadata", {})
        defined_plugins = request.__dict__.setdefault("_archivebox_file_icon_templates", set())
        definitions = []
        plugins_with_icons = []
        plugins_to_size = set()
        for plugin in plugins_with_output:
            if plugin not in icon_metadata:
                icon = str(get_plugin_icon(plugin))
                if not plugin_icon_is_hidden(plugin) and icon.strip():
                    cover = icon
                    if asset := get_plugin_icon_asset(plugin):
                        url = reverse("plugin-icon", kwargs={"plugin": plugin, "fingerprint": asset[0]})
                        image = f'src="{escape(url)}" width="16" height="16" alt=""'
                        svg_start = icon.index("<svg")
                        wrapper = icon[icon.index("<span ") : svg_start]
                        icon = f"{icon[:svg_start]}<img {image}>{icon[icon.rindex('</svg>') + 6 :]}"
                        cover = icon
                        # Only the packaged badge has the same look on an img.
                        # The popup template keeps the full wrapper and artwork credits.
                        badge = f"abx-output-icon abx-output-icon--{plugin}"
                        if get_plugin_catalog()[plugin].path.parent == BUILTIN_PLUGINS_DIR and re.fullmatch(
                            rf'<span class="{badge}" title="[^"]*"(?: role="img" aria-label="[^"]*")?>',
                            wrapper,
                        ):
                            cover = f'<img class="{badge}" {image}>'
                    ordering = output_plugin_order(plugin)
                    fragment = build_snapshot_detail_path("", output_path=ordering.plugin, prefix="")
                    icon_metadata[plugin] = (ordering, escape(display_plugin_name(plugin)), icon, cover, fragment)
                else:
                    icon_metadata[plugin] = None
            metadata = icon_metadata[plugin]
            if metadata is None:
                continue
            plugins_with_icons.append(plugin)
            if metadata[0].rank is None:
                plugins_to_size.add(plugin)

        # Ranked outputs ignore size. For unranked outputs include every
        # sibling so shared-file deduplication still matches the detail stack.
        sizes = plugin_output_sizes(result for result in results if result.plugin in plugins_to_size) if plugins_to_size else {}
        plugins_with_icons.sort(key=lambda plugin: icon_metadata[plugin][0].sort_key(sizes.get(plugin)))
        for plugin in plugins_with_icons:
            ordering, label, icon, _, fragment = icon_metadata[plugin]
            result = plugins_with_output[plugin]
            if isinstance(result, ArchiveResult):
                output_path = result.embed_path()
                anchor_path = get_snapshot_output_anchor(plugin, output_path) if output_path else None
                if not anchor_path:
                    continue
                target_fragment = build_snapshot_detail_path("", output_path=anchor_path, prefix="")
            elif result.icon_anchor():
                target_fragment = fragment
            else:
                continue

            # List results link to the same plugin card on each snapshot. Keep
            # only alternate file fragments in the row and share the usual link
            # with the existing artwork template.
            icons_by_group[ordering.group].append(plugin if target_fragment == fragment else (plugin, target_fragment))
            if plugin not in defined_plugins:
                # Template contents remain inert. Off-cover image requests and
                # popup DOM are both deferred until a pile is opened.
                definitions.append(
                    f'<template id="abx-file-icon-{escape(plugin)}" data-label="{label}" data-fragment="{escape(fragment)}">{icon}</template>',
                )
                defined_plugins.add(plugin)

        output = []
        for group_id, label in OUTPUT_GROUPS:
            icons = icons_by_group[group_id]
            if not icons:
                continue
            column = len(output)
            label = escape(label)
            pile_style = f' style="--files-icon-popup-left:{column * -22}px"' if column else ""
            top = icons[0]
            top_plugin = top if isinstance(top, str) else top[0]
            _, top_label, _, cover, default_fragment = icon_metadata[top_plugin]
            top_fragment = default_fragment if isinstance(top, str) else top[1]
            # JSON strings use double quotes. A single-quoted attribute avoids
            # escaping those quotes while still protecting plugin names.
            members = escape(json.dumps(icons, ensure_ascii=False, separators=(",", ":")), quote=False).replace("'", "&#x27;")
            output.append(
                f'<span class="files-icon-pile files-icon-pile--{escape(group_id)}" role="group" aria-label="{label} saved outputs" '
                f"data-files-icons='{members}'{pile_style}>"
                f'<a href="{detail_url}{escape(top_fragment)}" class="files-icon-pile-top files-icon-pile-cover files-icon-plugin--{escape(top_plugin)}" '
                f'aria-label="{top_label}" data-tooltip="{label}">{cover}</a></span>',
            )

        return mark_safe(
            f'{"".join(definitions)}<span class="files-icons files-icons--compact" style="font-size: 1em;">{"".join(output)}</span>',
        )

    @admin.display(empty_value="")
    def size(self, obj):
        archive_size = self._get_progress_stats(obj)["output_size"] or 0
        if archive_size:
            size_txt = printable_filesize(archive_size)
            if archive_size > 52428800:
                size_txt = mark_safe(f"<b>{size_txt}</b>")
        else:
            return ""
        return format_html(
            '<a href="{}" title="View all files">{}</a>',
            self.get_snapshot_files_url(obj),
            size_txt,
        )

    @admin.display(
        description="Status",
        ordering="status",
    )
    def status_with_progress(self, obj):
        """Show status with progress bar for in-progress snapshots."""
        stats = self._get_progress_stats(obj)

        if obj.status == obj.StatusChoices.STARTED:
            return obj.progress_bar(stats)

        if obj.status == obj.StatusChoices.QUEUED and self.public_context is None:
            from archivebox.progressmonitor.collection import rate_limit_until

            if until := rate_limit_until(self.request, obj.crawl_id, obj.pk, obj.retry_at):
                return format_html('<span class="snapshot-status-queued" data-rate-limited-until="{}">queued</span>', str(until))

        # Status badge colors
        status_colors = {
            "queued": ("light-dark(#f59e0b, #edd195)", "light-dark(#fef3c7, #403520)"),  # amber
            "paused": ("light-dark(#1d4ed8, var(--blue))", "light-dark(#dbeafe, var(--selected))"),  # blue
            "sealed": ("light-dark(#10b981, #81d7aa)", "light-dark(#d1fae5, #203e34)"),  # green
            "succeeded": ("light-dark(#10b981, #81d7aa)", "light-dark(#d1fae5, #203e34)"),  # green
            "failed": ("light-dark(#ef4444, #ff9996)", "light-dark(#fee2e2, #48282e)"),  # red
            "backoff": ("light-dark(#f59e0b, #edd195)", "light-dark(#fef3c7, #403520)"),  # amber
            "skipped": ("light-dark(#6b7280, var(--muted))", "light-dark(#f3f4f6, var(--base))"),  # gray
        }
        color_status = obj.status
        status_label = status_description = obj.status.upper()
        status_class = f"snapshot-status-{obj.status}"
        # Sealing can just end a crawl's queued work. Keep the DB lifecycle,
        # but explain missing outputs without guessing why the crawl stopped.
        if obj.status == obj.StatusChoices.SEALED and not stats["succeeded"] and not stats["output_size"]:
            color_status = "failed" if stats["failed"] else "skipped"
            status_label, message = self._sealed_output_status(
                obj,
                has_results=bool(stats["observed_total"]),
                failed=stats["failed"],
            )
            status_description = f"{status_description}: {message}"
            status_class += " snapshot-status-no-outputs"
        fg_color, bg_color = status_colors.get(color_status, ("light-dark(#6b7280, var(--muted))", "light-dark(#f3f4f6, var(--base))"))

        return format_html(
            '<span class="{}" title="{}" style="display: inline-block; padding: 2px 8px; border-radius: 12px; '
            'font-size: 11px; font-weight: 500; background: {}; color: {};">{}</span>',
            status_class,
            status_description,
            bg_color,
            fg_color,
            status_label,
        )

    @admin.display(
        description="Size",
        ordering="output_size",
        empty_value="",
    )
    def size_with_stats(self, obj):
        """Keep the admin size link and its large-file threshold intact."""
        # One hook can save several results. Match the live file count,
        # while progress continues to count each completed hook only once.
        results = self._get_prefetched_results(obj)
        count = (
            sum(result.status == "succeeded" for result in results) if results is not None else self._get_progress_stats(obj)["succeeded"]
        )
        return format_html(
            '{}<small title="{} successful outputs">{} result{}</small>',
            self.size(obj) or "—",
            count,
            count,
            "" if count == 1 else "s",
        )

    def _get_progress_stats(self, obj):
        cached_stats = obj.__dict__.get("_admin_progress_stats")
        if cached_stats is not None:
            return cached_stats

        from collections import Counter

        results = self._get_prefetched_results(obj)
        counts = Counter(result.status for result in results) if results is not None else None
        obj._admin_progress_stats = obj.get_progress_stats(counts=counts, expected=self._get_expected_hook_total(obj))
        return obj._admin_progress_stats

    def _get_prefetched_results(self, obj):
        if "_admin_output_results" in obj.__dict__:
            return obj.__dict__["_admin_output_results"]
        if "_admin_archiveresults" in obj.__dict__:
            return obj.__dict__["_admin_archiveresults"]
        if "archiveresult_set" in obj.__dict__.get("_prefetched_objects_cache", {}):
            return obj.archiveresult_set.all()
        return None

    def _get_expected_hook_total(self, obj) -> int:
        try:
            request = self.request
            if request.resolver_match.url_name in {"core_snapshot_changelist", "core_snapshot_change"}:
                return 0

            crawl = obj.crawl
            snapshot_config = obj.config or {}
            crawl_config = crawl.config or {}
            has_scoped_config = bool(snapshot_config or crawl_config)

            if request is not None and not has_scoped_config:
                cached_total = request.__dict__.get("archivebox_expected_snapshot_hook_total")
                if cached_total is None:
                    config = request.archivebox_config
                    cached_total = len(discover_hooks("Snapshot", config=config))
                    request.archivebox_expected_snapshot_hook_total = cached_total
                return cached_total

            if request is not None:
                scoped_cache = request.__dict__.get("archivebox_expected_snapshot_hook_totals_by_scope")
                if scoped_cache is None:
                    scoped_cache = {}
                    request.archivebox_expected_snapshot_hook_totals_by_scope = scoped_cache
                if snapshot_config:
                    cache_key = ("snapshot", json.dumps(snapshot_config, sort_keys=True, default=str))
                else:
                    cache_key = ("crawl", json.dumps(crawl_config, sort_keys=True, default=str))
                cached_total = scoped_cache.get(cache_key)
                if cached_total is None:
                    config = get_config(crawl=crawl, snapshot=obj if snapshot_config else None)
                    cached_total = len(discover_hooks("Snapshot", config=config))
                    scoped_cache[cache_key] = cached_total
                return cached_total

            return len(discover_hooks("Snapshot", config=get_config(crawl=crawl, snapshot=obj if snapshot_config else None)))
        except Exception:
            return 0

    def _get_prefetched_tags(self, obj):
        prefetched_cache = obj.__dict__.get("_prefetched_objects_cache", {})
        if "tags" in prefetched_cache:
            return list(prefetched_cache["tags"])
        return None

    def _get_ordering_fields(self, request):
        ordering = request.GET.get("o")
        if not ordering:
            return set()
        fields = set()
        for part in ordering.split("."):
            if not part:
                continue
            try:
                idx = abs(int(part)) - 1
            except ValueError:
                continue
            if 0 <= idx < len(self.list_display):
                fields.add(self.list_display[idx])
        return fields

    @admin.display(
        description="Original URL",
        ordering="url",
    )
    def url_str(self, obj):
        return format_html(
            '<a class="snapshot-original-url" href="{}" data-original-url="{}"><code style="user-select: all;">{}</code></a>',
            obj.url,
            obj.url,
            snapshot_url_text(obj.url),
        )

    @admin.display(description="Health", ordering="health")
    def health_display(self, obj):
        h = obj.health
        color = "light-dark(green, #81d7aa)" if h >= 80 else "orange" if h >= 50 else "light-dark(red, #ff9996)"
        return format_html('<span style="color: {};">{}</span>', color, h)

    def grid_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["snapshot_is_grid_view"] = True
        # The list URL would render a whole table before the browser restores
        # the preferred grid. Keep sidebar mode and root links on this route.
        extra_context["library_root_url"] = request.path
        return self.changelist_view(request, extra_context=extra_context)

    @admin.action(
        description="🔁 Redo Failed",
        permissions=["change"],
    )
    def update_snapshots(self, request, queryset):
        queued = sum(snapshot.retry_failed_archiveresults() for snapshot in queryset)
        if queued:
            messages.success(request, f"Queued {queued} snapshots for full re-archive.")
        else:
            messages.info(request, "No failed extractors were found in the selected snapshots.")

    def has_crawl_outlinks_permission(self, request):
        # Match the native Add view's permission to override crawl limits.
        return request.user.is_active and request.user.is_superuser

    @admin.action(description="🕸️ Crawl outlinks", permissions=["crawl_outlinks"])
    def crawl_outlinks(self, request, queryset, *, entire_domain=False):
        from django.template.response import TemplateResponse
        from django_url_rules.filters import generated_host_allowlist
        from archivebox.misc.util import iri_to_uri, validate_url

        urls = queryset.order_by().values_list("url", flat=True).iterator(chunk_size=2000)
        if entire_domain:
            roots = {}
            for url in urls:
                parts = urlsplit(iri_to_uri(validate_url(url)))
                if not parts.hostname:
                    raise ValueError("Missing domain")
                host = parts.hostname.lower()
                host = f"[{host}]" if ":" in host else host
                authority = f"{host}:{parts.port}" if parts.port is not None else host
                # Many selected articles can share one host. Keep only one
                # root per authority, preferring HTTPS when both were saved;
                # article paths, queries, fragments and credentials aren't seeds.
                if authority not in roots or parts.scheme == "https":
                    roots[authority] = parts._replace(netloc=authority, path="/", query="", fragment="").geturl()
            seeds = [url for host, root in roots.items() for url in (root, f"https://{host}/sitemap.xml")]
        else:
            seeds = list(dict.fromkeys(urls))
        if not seeds:
            self.message_user(request, "No snapshots selected.", level=messages.WARNING)
            return None

        # Reuse the tab-local import handoff: thousands of selected URLs and
        # host filters cannot safely fit in a redirect's query string. Django
        # resolves select_across and permissions before anything reaches Add.
        source = "\n".join(seeds)
        fields = {
            "depth": "4" if entire_domain else "1",
            "max_urls": "1000" if entire_domain else "100",
            # Outlinks must refresh the already archived seeds to discover links.
            "url_filters_only_new": entire_domain,
        }
        if entire_domain:
            fields.update(
                permissions="private",
                crawl_max_concurrent_snapshots="2",
                crawl_timeout="3600",
                url_filters_same_domain_only=True,
                url_filters_subpaths_only=False,
                url_filters_allowlist=generated_host_allowlist(source),
            )
        return TemplateResponse(
            request,
            "admin/add_input_handoff.html",
            {
                # Render quantity controls with their final values/units on
                # the server. Only bounded settings belong in the URL; seeds
                # and the potentially large host allowlist stay in the handoff.
                "add_url": reverse("add", query={key: value for key, value in fields.items() if not key.startswith("url_filters_")}),
                "add_input": {"files": [], "text": source, "fields": fields},
            },
        )

    @admin.action(description="🌐 Crawl entire domain", permissions=["crawl_outlinks"])
    def crawl_entire_domain(self, request, queryset):
        return self.crawl_outlinks(request, queryset, entire_domain=True)

    @admin.action(
        description="🆕 Archive Now",
        permissions=["add"],
    )
    def resnapshot_snapshot(self, request, queryset):
        snapshots = list(queryset)
        if not snapshots:
            messages.info(request, "No snapshots selected.")
            return

        urls = "\n".join(snapshot.url for snapshot in snapshots if snapshot.url)
        if not urls:
            messages.info(request, "No valid snapshot URLs were found to archive.")
            return

        from archivebox.cli.archivebox_add import add

        # "Archive Now" is an explicit user re-archive — force ONLY_NEW=False
        # on the resulting crawl so existing snapshots don't cause the crawl to
        # seal immediately with zero new snapshots (the default ONLY_NEW=True
        # would skip any URLs that have ever been archived before).
        crawl, _ = add(urls=urls, bg=True, config={"ONLY_NEW": False})

        messages.success(
            request,
            f"Created 1 queued crawl with {len(snapshots)} URL(s). The background runner will create snapshots and process them.",
        )

        # Redirect to the new crawl's admin page so the user lands on the
        # work-in-progress crawl, not the old snapshot they re-archived from.
        # A snapshot-view redirect would race the runner — the new snapshot
        # may sit queued for a while before the runner creates the DB row.
        return redirect(f"/admin/crawls/crawl/{crawl.id}/change/#snapshots")

    @admin.action(
        description="🔄 Redo",
        permissions=["change"],
    )
    def overwrite_snapshots(self, request, queryset):
        queued = sum(snapshot.archive(overwrite=True) for snapshot in queryset)

        messages.success(
            request,
            f"Queued {queued} snapshots for full re-archive (overwriting existing). The background runner will process them.",
        )

    @admin.action(description="🗑️ Delete", permissions=["delete"])
    def delete_selected(
        self,
        request,
        queryset,
        *,
        confirmation_action="delete_selected",
        confirmation_selected=None,
        confirmation_across=True,
    ):
        from django.core import signing
        from django.template.response import TemplateResponse

        if not self.has_delete_permission(request):
            raise PermissionDenied
        if not request.user.is_superuser and confirmation_action == "delete_selected":
            # Staff retain related-model permission and protected-object checks.
            # Never let Django's confirmed action physically delete the rows.
            from django.contrib.admin.actions import delete_selected

            if request.POST.get("post"):
                _, _, permissions, protected = self.get_deleted_objects(queryset, request)
                if permissions:
                    raise PermissionDenied
                if not protected:
                    return self.delete_snapshots(request, queryset)
            return delete_selected(self, request, queryset)
        salt = "archivebox.snapshot-delete-selection"
        limit = 25000
        source_selection = (
            {"ids": sorted(confirmation_selected), "across": confirmation_across} if confirmation_selected is not None else None
        )
        if request.POST.get("post"):
            try:
                selection = signing.loads(request.POST.get("selection", ""), salt=salt, max_age=3600)
                ids = selection["ids"]
                if (
                    selection["user"] != str(request.user.pk)
                    or selection["scope"] != request.get_full_path()
                    or selection.get("action", "delete_selected") != confirmation_action
                    or selection.get("source_selection") != source_selection
                    or not isinstance(ids, list)
                    or not 0 < len(ids) <= limit
                ):
                    raise ValueError("Invalid selection")
            except (signing.BadSignature, KeyError, TypeError, ValueError):
                return HttpResponseBadRequest("Deletion confirmation expired or is invalid. Select snapshots again.")
            # Reapply current admin authorization/filtering, but never expand the
            # immutable confirmed set, including when select_across was used.
            from archivebox.api.webhook_membership import track_membership

            if not request.user.is_superuser:
                _, _, permissions, protected = self.get_deleted_objects(queryset.filter(pk__in=ids), request)
                if permissions:
                    raise PermissionDenied
                if protected:
                    return HttpResponseBadRequest("Protected snapshots cannot be deleted.")
            total = 0
            # One membership transition, even for limit-based smart folders;
            # each durable status update still uses a short bounded statement.
            with track_membership(lambda: ids):
                for start in range(0, len(ids), 400):
                    total += (
                        queryset.filter(pk__in=ids[start : start + 400])
                        .exclude(status=Snapshot.DELETING_STATE)
                        .request_delete(bulk=len(ids) > 1)
                    )
            messages.success(request, f"Queued {total} snapshots for deletion. The background runner will remove and verify their files.")
            return None

        # Do not call Django's nested deletion collector: cleanup is asynchronous,
        # and enumerating ArchiveResults/processes/files can take minutes on NAS.
        ids = [str(pk) for pk in queryset.order_by("pk").values_list("pk", flat=True)[: limit + 1]]
        if len(ids) > limit:
            return HttpResponseBadRequest(f"Select at most {limit:,} snapshots per deletion confirmation.")
        if not ids:
            if confirmation_action != "delete_selected":
                self.message_user(request, "No snapshots match the selection.", level=messages.INFO)
            return None
        if not request.user.is_superuser:
            _, _, permissions, protected = self.get_deleted_objects(queryset, request)
            if permissions:
                raise PermissionDenied
            if protected:
                return HttpResponseBadRequest("Protected snapshots cannot be deleted.")
        context = {
            **self.admin_site.each_context(request),
            "title": "Confirm snapshot deletion",
            "opts": self.model._meta,
            "selection": signing.dumps(
                {
                    "user": str(request.user.pk),
                    "scope": request.get_full_path(),
                    "ids": ids,
                    "action": confirmation_action,
                    "source_selection": source_selection,
                },
                salt=salt,
                compress=True,
            ),
            "count": len(ids),
            "preview": list(queryset.filter(pk__in=ids[:20]).order_by("pk").values_list("pk", "url")),
            "confirmation_action": confirmation_action,
            "confirmation_selected": confirmation_selected if confirmation_selected is not None else [ids[0]],
            "confirmation_across": confirmation_across,
            "confirmation_url": request.get_full_path(),
        }
        return TemplateResponse(request, "admin/core/snapshot/queue_deletion_confirmation.html", context)

    @admin.action(
        description="🗑️ Delete",
        permissions=["delete"],
    )
    def delete_snapshots(self, request, queryset):
        """Keep the rows until the runner removes and verifies their files."""
        total = queryset.request_delete()
        messages.success(
            request,
            f"Queued {total} snapshots for deletion. They remain visible as Deleting until ArchiveBox verifies their files are removed.",
        )

    @admin.action(
        description="+",
        permissions=["change"],
    )
    def add_tags(self, request, queryset):
        from archivebox.api.webhook_events import snapshot_tag_rules
        from archivebox.api.webhook_membership import track_membership
        from archivebox.core.models import SnapshotTag

        # Get tags from the form - now comma-separated string
        tags_str = request.POST.get("tags", "")
        if not tags_str:
            messages.warning(request, "No tags specified.")
            return

        tag_names = [name.strip() for name in tags_str.split(",") if name.strip()]
        tags = []
        for name in tag_names:
            tag, _ = get_or_create_tag(
                name,
                created_by=request.user if request.user.is_authenticated else None,
            )
            tags.append(tag)

        # Get snapshot IDs efficiently (works with select_across for all pages)
        snapshot_ids = list(queryset.values_list("id", flat=True))
        num_snapshots = len(snapshot_ids)

        tag_ids = [tag.pk for tag in tags]
        with track_membership(snapshot_ids):
            if snapshot_tag_rules("TAGGED", tag_ids).exists():
                for snapshot in queryset:
                    snapshot.add_tag_ids(tag_ids, emit_relationship=False)
            else:
                for tag_id in tag_ids:
                    SnapshotTag.objects.bulk_create(
                        [SnapshotTag(snapshot_id=sid, tag_id=tag_id) for sid in snapshot_ids],
                        ignore_conflicts=True,
                        batch_size=1000,
                    )

        messages.success(
            request,
            f"Added {len(tags)} tag(s) to {num_snapshots} Snapshot(s).",
        )

    @admin.action(
        description="–",
        permissions=["change"],
    )
    def remove_tags(self, request, queryset):
        from archivebox.api.webhook_membership import track_membership
        from archivebox.core.models import SnapshotTag

        # Get tags from the form - now comma-separated string
        tags_str = request.POST.get("tags", "")
        if not tags_str:
            messages.warning(request, "No tags specified.")
            return

        # Parse comma-separated tag names and find matching Tag objects (case-insensitive)
        tag_names = [name.strip() for name in tags_str.split(",") if name.strip()]
        tags = []
        for name in tag_names:
            tag = Tag.objects.filter(name__iexact=name).first()
            if tag:
                tags.append(tag)

        if not tags:
            messages.warning(request, "No matching tags found.")
            return

        # Get snapshot IDs efficiently (works with select_across for all pages)
        snapshot_ids = list(queryset.values_list("id", flat=True))
        num_snapshots = len(snapshot_ids)
        tag_ids = [t.pk for t in tags]

        with track_membership(snapshot_ids):
            deleted_count = SnapshotTag.remove_links(
                SnapshotTag.objects.filter(snapshot_id__in=snapshot_ids, tag_id__in=tag_ids),
                tag_ids,
            )

        messages.success(
            request,
            f"Removed {len(tags)} tag(s) from {num_snapshots} Snapshot(s) ({deleted_count} associations deleted).",
        )
