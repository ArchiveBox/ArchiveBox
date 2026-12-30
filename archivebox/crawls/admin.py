__package__ = "archivebox.crawls"

from django_url_filters.filters import split_filter_patterns
import json
from copy import copy
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import urlparse

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.views.main import ChangeList
from django.core.paginator import Paginator
from django.db import transaction
from django.contrib.admin.options import ActionLocation
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, Count, F, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponseBadRequest, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe
from django_object_actions import action

from archivebox.config.common import ArchiveBoxConfig, config_field_metadata, get_config
from archivebox.core.admin_permissions import PermissionsAdminMixin, ScopedAdminMixin
from archivebox.base_models.admin import BaseModelAdmin, ConfigEditorMixin, related_preview, restore_masked_config_values
from archivebox.core.models import ArchiveResult, Folder, FolderQuerySet, Snapshot
from archivebox.core.permissions import (
    PERMISSIONS_CHOICES,
    PERMISSIONS_META,
    PERMISSIONS_PRIVATE,
    can_manage_sharing,
    can_view_snapshots,
    render_permission_icon,
    scoped_records,
)
from archivebox.core.routes_util import build_snapshot_detail_url, build_snapshot_export_urls, domain_favicon_url
from archivebox.core.forms import URLFiltersField
from django_schedule_presets.widgets import ScheduleWidget
from archivebox.core.widgets import FolderPicker, TagEditorWidget
from archivebox.crawls.models import Crawl, CrawlSchedule
from django_queryset_pagination.paginators import AcceleratedPaginator, queryset_page_count
from archivebox.progressmonitor.views import progress_endpoint
from archivebox.workers.models import RETRY_AT_MAX
from archivebox.plugins.forms import PLUGIN_GROUPS, PluginConfigFormMixin

if TYPE_CHECKING:
    from django.contrib.admin.options import _FieldsetSpec
    from archivebox.core.admin_snapshots import SnapshotAdmin


def crawl_diagram(site, request, obj):
    """Parents are singular. Every downstream preview is scoped to the current record."""
    from archivebox.machine.models import Binary, Process
    from archivebox.personas.models import Persona

    def visible(model, record=None):
        return site.get_model_admin(model).has_view_or_change_permission(request, record)

    diagram = {"current": obj._meta.model_name}
    # Project only the columns used by the icons and links. In particular,
    # avoid fetching URL lists, plugin output, environments or persona config.
    # Each preview needs its own row scope. A shared child doesn't
    # grant the rest of the tree, and a visible parent can have private children.
    crawls = scoped_records(request.user, Crawl.objects.only("persona_id", "schedule_id", "label", "status")).order_by("-created_at")
    snapshots = scoped_records(request.user, Snapshot.objects.only("url", "crawl_id", "bookmarked_at")).order_by("-created_at")
    results = scoped_records(request.user, ArchiveResult.objects.only("plugin", "status")).order_by("-created_at")
    schedules = scoped_records(request.user, CrawlSchedule.objects.only("schedule", "label"))
    personas = scoped_records(request.user, Persona.objects.only("name"))
    crawl = snapshot = None
    if isinstance(obj, Persona):
        diagram["persona"] = obj
        if visible(CrawlSchedule) and visible(Crawl):
            diagram["schedules"] = related_preview(schedules.order_by("-created_at"), {"template__persona_id": obj.pk})
        if visible(Crawl):
            diagram["crawls"] = related_preview(crawls, {"persona_id": obj.pk})
    elif isinstance(obj, CrawlSchedule):
        diagram["schedule"] = obj
        if visible(Crawl):
            diagram["crawls"] = related_preview(crawls, {"schedule_id": obj.pk})
            # The template determines the persona, even before the first run.
            if visible(Persona):
                diagram["persona"] = personas.filter(crawls=obj.template_id).first()
    elif isinstance(obj, Crawl):
        crawl = obj
    elif isinstance(obj, Snapshot):
        snapshot = obj
    elif isinstance(obj, ArchiveResult):
        diagram["result"] = obj
        if visible(Snapshot):
            snapshot = obj.snapshot
        if obj.process_id and visible(Process):
            process = obj.process
            diagram["process"] = process
            if process.binary_id and visible(Binary):
                diagram["binary"] = process.binary

    if snapshot:
        diagram["snapshot"] = snapshot
        if visible(Crawl, snapshot.crawl):
            crawl = snapshot.crawl
    if crawl:
        diagram["crawl"] = crawl
        if crawl.persona_id and visible(Persona):
            diagram["persona"] = personas.filter(pk=crawl.persona_id).first()
        if crawl.schedule_id and visible(CrawlSchedule):
            diagram["schedule"] = schedules.filter(pk=crawl.schedule_id).first()

    if visible(Snapshot) and not isinstance(obj, ArchiveResult):
        if snapshot:
            result_filter = "snapshot_id"
        elif visible(Crawl):
            key = {Persona: "crawl__persona_id", CrawlSchedule: "crawl__schedule_id", Crawl: "crawl_id"}[type(obj)]
            diagram["snapshots"] = related_preview(snapshots, {key: obj.pk})
            result_filter = f"snapshot__{key}"
        else:
            return diagram
        if visible(ArchiveResult):
            diagram["results"] = related_preview(results, {result_filter: obj.pk})
    return diagram


class MaxDepthListFilter(admin.SimpleListFilter):
    title = "max depth"
    parameter_name = "max_depth"

    def lookups(self, request, model_admin):
        return [(str(depth), str(depth)) for depth in range(5)]

    def queryset(self, request, queryset):
        value = self.value()
        if value is not None and value.isdigit():
            return queryset.filter(max_depth=int(value))
        return queryset


def render_snapshots_list(snapshots_qs, request=None, crawl=None, page_size=50, prefix="snapshots"):
    """Render a nice inline list view of snapshots with status, title, URL, and progress."""

    query_param = f"{prefix}_q"
    status_param = f"{prefix}_status"
    page_param = f"{prefix}_page"
    query = (request.GET.get(query_param, "") if request is not None else "").strip()
    status_filter = (request.GET.get(status_param, "") if request is not None else "").strip()
    valid_statuses = {choice[0] for choice in Snapshot.StatusChoices.choices}

    filtered_qs = scoped_records(request.user, snapshots_qs) if request is not None else snapshots_qs
    if query:
        from archivebox.misc.util import filter_queryset_by_uuid_substring

        id_match_pks = list(filter_queryset_by_uuid_substring(filtered_qs, query).values_list("pk", flat=True)[:100])
        filtered_qs = filtered_qs.filter(Q(pk__in=id_match_pks) | Q(url__icontains=query) | Q(title__icontains=query))
    if status_filter in valid_statuses:
        filtered_qs = filtered_qs.filter(status=status_filter)

    # Page narrow IDs first. Skipped rows and the lookahead never need
    # ArchiveResult counters, manifests or icon prefetches.
    try:
        page_number = int(request.GET.get(page_param, 1)) if request is not None else 1
    except ValueError:
        page_number = 1
    ids = filtered_qs.order_by("-created_at", "-pk").values_list("pk", flat=True)
    start = (page_number - 1) * page_size
    page_ids = list(ids[start : start + page_size + 1]) if 0 <= start < 2**63 - page_size else []
    if not page_ids and page_number != 1:
        # Match Paginator.get_page for stale links when the last page can
        # be found cheaply. A slow total should still leave a usable page.
        total = queryset_page_count(filtered_qs)
        page_number = max(1, ((total or 0) + page_size - 1) // page_size)
        start = (page_number - 1) * page_size
        page_ids = list(ids[start : start + page_size + 1])
    paginator = Paginator(range(start + len(page_ids)), page_size)
    page_obj = paginator.get_page(page_number)
    snapshots = (
        filtered_qs.filter(pk__in=page_ids[:page_size])
        .order_by("-created_at", "-pk")
        .select_related("crawl__created_by")
        .annotate(
            total_results=ArchiveResult.snapshot_count_expr(),
            succeeded_results=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.SUCCEEDED),
            failed_results=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.FAILED),
            started_results=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.STARTED),
            skipped_results=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.SKIPPED),
            snapshot_permissions=F("permissions"),
        )
    )

    def querystring(**updates):
        if request is None:
            return "#"
        params = request.GET.copy()
        for key, value in updates.items():
            if value in (None, ""):
                params.pop(key, None)
            else:
                params[key] = str(value)
        return f"?{params.urlencode()}" if params else "?"

    preserved_inputs = ""
    if request is not None:
        managed_params = {query_param, status_param, page_param}
        preserved_inputs = "".join(
            f'<input type="hidden" name="{escape(key)}" value="{escape(value)}">'
            for key, values in request.GET.lists()
            if key not in managed_params
            for value in values
        )

    status_options = "".join(
        f'<option value="{escape(value)}"{" selected" if status_filter == value else ""}>{escape(label)}</option>'
        for value, label in Snapshot.StatusChoices.choices
    )

    controls = f"""
        <div class="crawl-snapshots-toolbar" style="display: flex; gap: 10px; align-items: center; justify-content: space-between; flex-wrap: wrap; padding: 10px 12px; background: light-dark(#f8fafc, var(--base)); border-bottom: 1px solid light-dark(#e2e8f0, var(--line));">
            <form method="get" style="display: flex; gap: 8px; align-items: center; flex: 1 1 540px; margin: 0;">
                {preserved_inputs}
                <input type="search" name="{query_param}" value="{escape(query)}" placeholder="Filter snapshots by title, URL, or ID"
                       style="min-width: 260px; flex: 1 1 360px; padding: 7px 10px; border: 1px solid light-dark(#cbd5e1, var(--line)); border-radius: 6px;">
                <select name="{status_param}" style="max-width: 170px; padding: 7px 10px; border: 1px solid light-dark(#cbd5e1, var(--line)); border-radius: 6px;">
                    <option value="">All statuses</option>
                    {status_options}
                </select>
                <input type="hidden" name="{page_param}" value="1">
                <button type="submit" class="button" style="padding: 7px 12px;">Filter</button>
                {f'<a href="{querystring(**{query_param: None, status_param: None, page_param: None})}" style="font-size: 12px; color: light-dark(#64748b, var(--muted));">Clear</a>' if query or status_filter else ""}
            </form>
            <div style="font-size: 12px; color: light-dark(#64748b, var(--muted)); white-space: nowrap;">
                {page_obj.start_index()}-{page_obj.end_index()}{"" if page_obj.has_next() else f" of {paginator.count}"}
            </div>
        </div>
    """

    if not snapshots:
        return mark_safe(f"""
            <div data-crawl-snapshots-list style="border: 1px solid light-dark(#ddd, var(--line)); border-radius: 6px; overflow: hidden; max-width: 100%;">
                {controls}
                <div style="color: light-dark(#666, var(--muted)); font-style: italic; padding: 12px;">No Snapshots found.</div>
            </div>
        """)

    # Status colors matching Django admin and progress monitor
    status_colors = {
        "queued": ("light-dark(#6c757d, var(--muted))", "light-dark(#f8f9fa, var(--base))"),  # gray
        "started": ("light-dark(#856404, #edd195)", "light-dark(#fff3cd, #403520)"),  # amber
        "paused": ("light-dark(#1d4ed8, var(--blue))", "light-dark(#dbeafe, var(--selected))"),  # blue
        "sealed": ("light-dark(#155724, #81d7aa)", "light-dark(#d4edda, #203e34)"),  # green
        "failed": ("light-dark(#721c24, #ff9996)", "light-dark(#f8d7da, #48282e)"),  # red
    }

    rows = []
    for snapshot in snapshots:
        status = snapshot.status or "queued"
        color, bg = status_colors.get(status, ("light-dark(#6c757d, var(--muted))", "light-dark(#f8f9fa, var(--base))"))
        permissions = snapshot.snapshot_permissions
        permission_icon, _permission_label, permission_fg, permission_bg = PERMISSIONS_META[permissions]

        # Calculate progress
        total = snapshot.total_results
        succeeded = snapshot.succeeded_results
        failed = snapshot.failed_results
        running = snapshot.started_results
        skipped = snapshot.skipped_results
        done = succeeded + failed + skipped
        pending = max(total - done - running, 0)
        progress_pct = int((done / total) * 100) if total > 0 else 0
        progress_text = f"{done}/{total}" if total > 0 else "-"
        progress_title = f"{succeeded} succeeded, {failed} failed, {running} running, {pending} pending, {skipped} skipped"
        progress_color = "light-dark(#28a745, #81d7aa)"
        if failed:
            progress_color = "light-dark(#dc3545, #ff9996)"
        elif running:
            progress_color = "light-dark(#17a2b8, #7edbd5)"
        elif pending:
            progress_color = "light-dark(#ffc107, #edd195)"

        # Truncate title and URL
        snapshot_title = snapshot.title or "Untitled"
        title = snapshot_title[:60]
        if len(snapshot_title) > 60:
            title += "..."
        url_display = snapshot.url[:50]
        if len(snapshot.url) > 50:
            url_display += "..."
        delete_button = ""
        exclude_button = ""
        if crawl is not None:
            delete_url = reverse("admin:crawls_crawl_snapshot_delete", args=[crawl.pk, snapshot.pk])
            exclude_url = reverse("admin:crawls_crawl_snapshot_exclude_domain", args=[crawl.pk, snapshot.pk])
            delete_button = f'''
                <button type="button"
                        class="crawl-snapshots-action"
                        data-post-url="{escape(delete_url)}"
                        data-confirm="Delete this snapshot from the crawl?"
                        title="Delete this snapshot from the crawl and remove its URL from the crawl queue."
                        aria-label="Delete snapshot"
                        style="border: 1px solid light-dark(#ddd, var(--line)); background: var(--paper); color: light-dark(#666, var(--muted)); border-radius: 4px; width: 28px; height: 28px; cursor: pointer;">🗑</button>
            '''
            exclude_button = f'''
                <button type="button"
                        class="crawl-snapshots-action"
                        data-post-url="{escape(exclude_url)}"
                        data-confirm="Exclude this domain from the crawl? This removes matching queued URLs, deletes pending matching snapshots, and blocks future matches."
                        title="Exclude this domain from this crawl. This removes matching URLs from the crawl queue, deletes pending matching snapshots, and blocks future matches."
                        aria-label="Exclude domain from crawl"
                        style="border: 1px solid light-dark(#ddd, var(--line)); background: var(--paper); color: light-dark(#666, var(--muted)); border-radius: 4px; width: 28px; height: 28px; cursor: pointer;">⊘</button>
            '''

        # Format date
        date_str = snapshot.created_at.strftime("%Y-%m-%d %H:%M") if snapshot.created_at else "-"
        detail_url = build_snapshot_detail_url(snapshot, request=request)
        favicon_url = domain_favicon_url(snapshot.url)

        rows.append(f'''
            <tr style="border-bottom: 1px solid light-dark(#eee, var(--line));">
                <td style="padding: 6px 8px; white-space: nowrap;">
                    <span style="display: inline-block; padding: 2px 8px; border-radius: 10px;
                                 font-size: 11px; font-weight: 500; text-transform: uppercase;
                                 color: {color}; background: {bg};">{status}</span>
                </td>
                <td style="padding: 6px 8px; white-space: nowrap; text-align: center;">
                    <span title="{permissions}" style="display:inline-flex; align-items:center; justify-content:center; width:22px; height:22px; border-radius:999px; font-size:12px; color:{permission_fg}; background:{permission_bg};">{permission_icon}</span>
                </td>
                <td style="padding: 6px 8px; white-space: nowrap;">
                    <a href="{escape(detail_url)}" style="text-decoration: none;">
                        <img src="{escape(favicon_url)}"
                             style="width: 16px; height: 16px; vertical-align: middle; margin-right: 4px;"
                             onerror="this.style.display='none'"/>
                    </a>
                </td>
                <td style="padding: 6px 8px; max-width: 300px;">
                    <a href="{snapshot.admin_change_url}" style="color: light-dark(#417690, var(--blue)); text-decoration: none; font-weight: 500;"
                       title="{escape(snapshot_title)}">{escape(title)}</a>
                </td>
                <td style="padding: 6px 8px; max-width: 250px;">
                    <a href="{escape(snapshot.url)}" target="_blank"
                       style="color: light-dark(#666, var(--muted)); text-decoration: none; font-family: monospace; font-size: 11px;"
                       title="{escape(snapshot.url)}">{escape(url_display)}</a>
                </td>
                <td style="padding: 6px 8px; white-space: nowrap; text-align: center;">
                    <div style="display: inline-flex; align-items: center; gap: 6px;" title="{escape(progress_title)}">
                        <div style="width: 60px; height: 6px; background: light-dark(#eee, var(--base)); border-radius: 3px; overflow: hidden;">
                            <div style="width: {progress_pct}%; height: 100%;
                                        background: {progress_color};
                                        transition: width 0.3s;"></div>
                        </div>
                        <a href="/admin/core/archiveresult/?snapshot__id__exact={snapshot.id}"
                           style="font-size: 11px; color: light-dark(#417690, var(--blue)); min-width: 35px; text-decoration: none;"
                           title="View archive results">{progress_text}</a>
                    </div>
                </td>
                <td style="padding: 6px 8px; white-space: nowrap; color: light-dark(#888, var(--muted)); font-size: 11px;">
                    {date_str}
                </td>
                {f'<td style="padding: 6px 8px; white-space: nowrap; text-align: right;"><div style="display: inline-flex; gap: 6px;">{exclude_button}{delete_button}</div></td>' if crawl is not None else ""}
            </tr>
        ''')

    pagination = ""
    if paginator.num_pages > 1:
        pagination = f"""
            <div style="display: flex; gap: 10px; align-items: center; justify-content: center; padding: 10px 12px; background: light-dark(#f8fafc, var(--base)); border-top: 1px solid light-dark(#e2e8f0, var(--line)); font-size: 12px;">
                {"<a class='button' style='padding: 5px 10px;' href='" + querystring(**{page_param: page_obj.previous_page_number()}) + "'>Previous</a>" if page_obj.has_previous() else "<span style='color:light-dark(#94a3b8, var(--muted));'>Previous</span>"}
                <span style="color: light-dark(#64748b, var(--muted));">Page {page_obj.number}{"" if page_obj.has_next() else f" of {paginator.num_pages}"}</span>
                {"<a class='button' style='padding: 5px 10px;' href='" + querystring(**{page_param: page_obj.next_page_number()}) + "'>Next</a>" if page_obj.has_next() else "<span style='color:light-dark(#94a3b8, var(--muted));'>Next</span>"}
            </div>
        """

    return mark_safe(f"""
        <div data-crawl-snapshots-list style="border: 1px solid light-dark(#ddd, var(--line)); border-radius: 6px; overflow: hidden; max-width: 100%;">
            {controls}
            <table style="width: 100%; border-collapse: collapse; font-size: 13px;">
                <thead>
                    <tr style="background: light-dark(#f5f5f5, var(--base)); border-bottom: 2px solid light-dark(#ddd, var(--line));">
                        <th style="padding: 8px; text-align: left; font-weight: 600; color: light-dark(#333, var(--ink));">Status</th>
                        <th style="padding: 8px 4px; text-align: center; font-weight: 600; color: light-dark(#333, var(--ink)); width: 22px;" title="Visibility">{
        render_permission_icon(PERMISSIONS_PRIVATE)
    }</th>
                        <th style="padding: 8px; text-align: left; font-weight: 600; color: light-dark(#333, var(--ink)); width: 24px;"></th>
                        <th style="padding: 8px; text-align: left; font-weight: 600; color: light-dark(#333, var(--ink));">Title</th>
                        <th style="padding: 8px; text-align: left; font-weight: 600; color: light-dark(#333, var(--ink));">URL</th>
                        <th style="padding: 8px; text-align: center; font-weight: 600; color: light-dark(#333, var(--ink));">Progress</th>
                        <th style="padding: 8px; text-align: left; font-weight: 600; color: light-dark(#333, var(--ink));">Created</th>
                        {
        '<th style="padding: 8px; text-align: right; font-weight: 600; color: light-dark(#333, var(--ink));">Actions</th>'
        if crawl is not None
        else ""
    }
                    </tr>
                </thead>
                <tbody>
                    {"".join(rows)}
                </tbody>
            </table>
            {pagination}
        </div>
        {
        '''
        <script>
        (function() {
            if (window.__archiveboxCrawlSnapshotActionsBound) {
                return;
            }
            window.__archiveboxCrawlSnapshotActionsBound = true;

            function getCookie(name) {
                var cookieValue = null;
                if (!document.cookie) {
                    return cookieValue;
                }
                var cookies = document.cookie.split(';');
                for (var i = 0; i < cookies.length; i++) {
                    var cookie = cookies[i].trim();
                    if (cookie.substring(0, name.length + 1) === (name + '=')) {
                        cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                        break;
                    }
                }
                return cookieValue;
            }

            document.addEventListener('click', function(event) {
                var button = event.target.closest('.crawl-snapshots-action');
                if (!button) {
                    return;
                }
                event.preventDefault();

                var confirmMessage = button.getAttribute('data-confirm');
                if (confirmMessage && !window.confirm(confirmMessage)) {
                    return;
                }

                button.disabled = true;

                fetch(button.getAttribute('data-post-url'), {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'X-CSRFToken': getCookie('csrftoken') || '',
                        'X-Requested-With': 'XMLHttpRequest'
                    }
                }).then(function(response) {
                    return response.json().then(function(data) {
                        if (!response.ok) {
                            throw new Error(data.error || 'Request failed');
                        }
                        return data;
                    });
                }).then(function() {
                    window.location.reload();
                }).catch(function(error) {
                    button.disabled = false;
                    window.alert(error.message || 'Request failed');
                });
            });
        })();
        </script>
        '''
        if crawl is not None
        else ""
    }
    """)


class CrawlAdminForm(PluginConfigFormMixin, forms.ModelForm):
    permissions_config = forms.ChoiceField(choices=PERMISSIONS_CHOICES, widget=forms.HiddenInput, required=False)
    include_core_settings = True
    settings_scopes = {"crawl_frozen"}
    plugin_group_specs = (*PLUGIN_GROUPS, ("importers", "importers_plugins", "Importers"))

    def settings_schemas(self):
        schemas = super().settings_schemas()
        # Workers resolve execution settings from the machine and persona.
        # The dedicated URL Filters editor already owns these three fields.
        core = schemas["archivebox"]
        core["properties"] = {
            key: prop
            for key, prop in core["properties"].items()
            if ArchiveBoxConfig.scope_for_key(key) in (self.settings_scopes or ())
            and key not in {"URL_ALLOWLIST", "URL_DENYLIST", "ONLY_NEW", "PERMISSIONS"}
        }
        return schemas

    def resolve_settings(self, config):
        crawl = copy(self.instance)
        crawl.config = config
        return get_config(crawl=crawl)

    @cached_property
    def plugin_groups(self):
        if "config" not in self.fields:
            return []
        crawl = self._plugin_grid_crawl
        runtime = get_config(crawl=crawl, persona=crawl.persona)
        persona_config = (crawl.persona.config or {}) if crawl.persona else {}
        self.settings_sources = {
            key: "Crawl" if key in (crawl.config or {}) else "Persona" if key in persona_config else "System default"
            for key in runtime.model_dump()
        }
        self.build_plugin_groups(runtime)
        return self.__dict__["plugin_groups"]

    def clean(self):
        super().clean()
        cleaned = self.cleaned_data
        if "config" in cleaned and "settings_editor" in self.data:
            config = cleaned["config"] or {}
            if not isinstance(config, dict):
                self.add_error("config", "Enter a JSON object.")
            else:
                # Masked settings can be objects. Restore their types before
                # the shared settings editor validates the resolved config.
                config = restore_masked_config_values(config, self.instance.config or {})
                cleaned["config"] = self.merge_settings(config, get_config(persona=self.instance.persona))
        return cleaned

    tags_editor = forms.CharField(
        label="Tags",
        required=False,
        widget=TagEditorWidget(),
        help_text="Defaults for new snapshots.",
    )
    url_filters = URLFiltersField(
        label="URL Filters",
        required=False,
        help_text="Set URL_ALLOWLIST / URL_DENYLIST for this crawl.",
    )

    class Meta:
        model = Crawl
        fields = "__all__"
        widgets: ClassVar[dict[str, forms.Widget]] = {
            "folder": FolderPicker(destination=True),
            "urls": forms.Textarea(
                attrs={
                    "rows": 4,
                    "style": "width: 100%; font-family: monospace; font-size: 13px;",
                    "placeholder": "https://example.com\nhttps://example2.com\n# Comments start with #",
                },
            ),
            "notes": forms.Textarea(
                attrs={
                    "rows": 1,
                    "style": "width: 100%; min-height: 0; resize: vertical;",
                },
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # ModelForm validation mutates the instance before redisplaying errors.
        self._plugin_grid_crawl = copy(self.instance)
        if self.instance._state.adding:
            self.fields["permissions_config"].initial = get_config(crawl=self.instance).PERMISSIONS
        else:
            self.fields.pop("permissions_config", None)
        if "folder" in self.fields:
            folder = cast(forms.ModelChoiceField, self.fields["folder"])
            folder.queryset = cast(FolderQuerySet, Folder.objects.all()).destinations()
            folder.empty_label = "No folder"
        if self.instance and self.instance.pk:
            self.initial["tags_editor"] = self.instance.tags_str
        if "config" not in self.fields:
            # Declared form fields survive ModelAdmin fieldset exclusions.
            self.fields.pop("url_filters", None)
            return
        config = dict(self.instance.config or {}) if self.instance and self.instance.pk else {}
        effective_only_new = self.effective_only_new(self.instance if self.instance and self.instance.pk else None)
        derived_filter_toggles = self.derive_filter_toggles(
            self.instance.urls if self.instance and self.instance.pk else "",
            config.get("URL_ALLOWLIST", ""),
        )
        self.initial["url_filters"] = {
            "allowlist": config.get("URL_ALLOWLIST", ""),
            "denylist": config.get("URL_DENYLIST", ""),
            "default_denylist": config.get("DEFAULT_URL_DENYLIST"),
            "persona_id": self.instance.persona_id,
            "same_domain_only": derived_filter_toggles["same_domain_only"],
            "subpaths_only": derived_filter_toggles["subpaths_only"],
            "only_new": effective_only_new,
        }

    @staticmethod
    def extract_url_line(line):
        line = str(line or "").strip()
        if not line or line.startswith("#"):
            return ""
        if line.startswith("{"):
            try:
                return str(json.loads(line).get("url", "")).strip()
            except (TypeError, ValueError, json.JSONDecodeError):
                return ""
        return line

    @staticmethod
    def regex_escape(text):
        escaped = ""
        for char in str(text or ""):
            escaped += f"\\{char}" if char in r".*+?^${}()|[]\\" else char
        return escaped

    @classmethod
    def generated_host_allowlist(cls, urls):
        seen = set()
        domains = []
        for raw_line in str(urls or "").splitlines():
            url = cls.extract_url_line(raw_line)
            if not url:
                continue
            parsed = urlparse(url)
            domain = (parsed.hostname or "").lower()
            # URL authorities include brackets around IPv6 literals, while
            # urllib's hostname strips them; match the actual URL spelling.
            domain = f"[{domain}]" if ":" in domain else domain
            if not domain or domain in seen:
                continue
            seen.add(domain)
            domains.append(domain)
        if not domains:
            return ""
        return "^https?://(" + "|".join(cls.regex_escape(domain) for domain in domains) + ")([:/]|$)"

    @staticmethod
    def subpath_prefix(pathname):
        path = str(pathname or "/")
        while "//" in path:
            path = path.replace("//", "/")
        if not path or path == "/":
            return "/"
        if path.endswith("/"):
            return path
        last_slash = path.rfind("/")
        last_part = path[last_slash + 1 :]
        if "." in last_part:
            return path[: last_slash + 1] or "/"
        return path

    @staticmethod
    def parsed_host_and_port(parsed):
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        try:
            port = parsed.port
        except ValueError:
            port = None
        return f"{host}:{port}" if port is not None else host

    @classmethod
    def generated_subpath_allowlist(cls, urls):
        seen = set()
        paths = []
        for raw_line in str(urls or "").splitlines():
            url = cls.extract_url_line(raw_line)
            if not url:
                continue
            parsed = urlparse(url)
            domain = (parsed.hostname or "").lower()
            if domain:
                seen.add(domain)
            host = cls.parsed_host_and_port(parsed)
            path = cls.subpath_prefix(parsed.path)
            path_key = f"{host}{path}"
            if not host or path_key in seen:
                continue
            seen.add(path_key)
            paths.append((host, path))
        if not paths:
            return ""
        patterns = []
        for host, path in paths:
            if path == "/":
                patterns.append(f"^https?://{cls.regex_escape(host)}([/?#]|$)")
            elif path.endswith("/"):
                patterns.append(f"^https?://{cls.regex_escape(host)}{cls.regex_escape(path)}")
            else:
                patterns.append(f"^https?://{cls.regex_escape(host)}{cls.regex_escape(path)}([/?#]|$)")
        return "\n".join(patterns)

    @classmethod
    def derive_filter_toggles(cls, urls, allowlist):
        normalized_allowlist = "\n".join(split_filter_patterns(allowlist))
        if not normalized_allowlist:
            return {"same_domain_only": False, "subpaths_only": False}
        if normalized_allowlist == cls.generated_subpath_allowlist(urls):
            return {"same_domain_only": True, "subpaths_only": True}
        if normalized_allowlist == cls.generated_host_allowlist(urls):
            return {"same_domain_only": True, "subpaths_only": False}
        return {"same_domain_only": False, "subpaths_only": False}

    @staticmethod
    def effective_only_new(crawl=None):
        if crawl is not None:
            return bool(get_config(crawl=crawl, resolve_plugins=False).ONLY_NEW)
        return bool(get_config(resolve_plugins=False).ONLY_NEW)

    def inherited_only_new(self, crawl):
        crawl_without_only_new = copy(crawl)
        config = restore_masked_config_values(crawl.config or {}, self.initial.get("config") or {})
        config.pop("ONLY_NEW", None)
        crawl_without_only_new.config = config
        return CrawlAdminForm.effective_only_new(crawl_without_only_new)

    def clean_tags_editor(self):
        tags_str = self.cleaned_data.get("tags_editor", "")
        tag_names = []
        seen = set()
        for raw_name in tags_str.split(","):
            name = raw_name.strip()
            if not name:
                continue
            lowered = name.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            tag_names.append(name)
        return ",".join(tag_names)

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.tags_str = self.cleaned_data.get("tags_editor", "")
        if visibility := self.cleaned_data.get("permissions_config"):
            instance.config = {**(instance.config or {}), "PERMISSIONS": visibility}
        if "url_filters" in self.fields and any(self.add_prefix(f"url_filters_{key}") in self.data for key in ("allowlist", "denylist")):
            url_filters = self.cleaned_data.get("url_filters") or {}
            # Frozen defaults can match today's inherited values. Only release
            # them back to inheritance when the user changes the filter.
            initial = self.initial["url_filters"]
            if any(url_filters.get(key, "") != (initial[key] or "") for key in ("allowlist", "denylist")):
                instance.set_url_filters(url_filters.get("allowlist", ""), url_filters.get("denylist", ""))
            only_new = bool(url_filters.get("only_new"))
            if only_new != initial["only_new"]:
                config = dict(instance.config or {})
                if only_new != self.inherited_only_new(instance):
                    config["ONLY_NEW"] = only_new
                else:
                    config.pop("ONLY_NEW", None)
                instance.config = config
        if commit:
            instance.save()
            instance.apply_crawl_config_filters()
            self.save_m2m()
        return instance


class CrawlChangeList(ChangeList):
    def get_ordering(self, request, queryset):
        # Keep running jobs first even when an old sortable-column URL supplies ?o=.
        return list(self.model_admin.get_ordering(request))


class CrawlAdmin(PermissionsAdminMixin, ConfigEditorMixin, BaseModelAdmin):
    form = CrawlAdminForm
    change_form_template = "admin/crawls/crawl/change_form.html"
    list_select_related = ()
    paginator = AcceleratedPaginator
    show_full_result_count = False
    list_display = (
        "short_id",
        "permissions_badge",
        "created_at",
        "owner",
        "num_total_snapshots",
        "depth",
        "status_with_stop_reason",
        "pause_resume_control",
        "label",
        "notes_preview",
        "urls_preview",
        "schedule_str",
        "retry_at",
    )
    sortable_by = ()
    search_fields = (
        "id",
        "created_by__username",
        "max_depth",
        "label",
        "notes",
        "schedule__id",
        "status",
        "urls",
    )

    readonly_fields = ("created_at", "modified_at")

    fieldsets = (
        (
            "URLs",
            {
                "fields": ("urls",),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Overview",
            {
                "fields": (
                    ("label", "status", "retry_at"),
                    ("max_depth", "folder", "schedule"),
                    ("created_by", "created_at", "modified_at"),
                    ("notes", "tags_editor"),
                ),
                "classes": ("card", "wide", "crawl-admin-overview"),
            },
        ),
        ("URL Filters", {"fields": ("url_filters",), "classes": ("wide", "collapse")}),
        ("Config", {"fields": ("config",), "classes": ("wide", "collapse", "crawl-admin-config")}),
    )
    add_fieldsets: ClassVar["_FieldsetSpec"] = (
        (
            "URLs",
            {
                "fields": ("urls",),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Overview",
            {
                "fields": (
                    ("label", "status", "retry_at"),
                    ("max_depth", "folder", "schedule", "created_by", "permissions_config"),
                    ("notes", "tags_editor"),
                ),
                "classes": ("card", "wide", "crawl-admin-overview"),
            },
        ),
        ("URL Filters", {"fields": ("url_filters",), "classes": ("wide", "collapse")}),
        ("Config", {"fields": ("config",), "classes": ("wide", "collapse", "crawl-admin-config")}),
    )

    list_filter = (MaxDepthListFilter, "schedule", "created_by", "status", "retry_at")
    ordering = (
        Case(When(status=Crawl.StatusChoices.STARTED, then=Value(0)), default=Value(1), output_field=IntegerField()),
        "-created_at",
        "-pk",
    )
    list_per_page = 50
    actions = (
        "pause_selected_crawls",
        "resume_selected_crawls",
        "seal_selected_crawls",
        "delete_selected_batched",
        "set_crawl_permissions",
    )
    change_actions = ("recrawl",)

    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        self.crawl_admin_base_config = None
        self.stop_reason_cache = {}

    class Media(BaseModelAdmin.Media):
        css = {"all": ["admin/crawls/crawl_change.css"]}
        js: ClassVar[tuple[str, ...]] = ("admin/crawls/crawl_admin.js",)

    def get_changelist(self, request, **kwargs):
        return CrawlChangeList

    def changelist_view(self, request, extra_context=None):
        self = copy(self)
        self.request = request
        self.crawl_admin_base_config = request.archivebox_config
        self.stop_reason_cache = {}
        response = super().changelist_view(request, extra_context)
        if isinstance(response, TemplateResponse) and response.context_data and (cl := response.context_data.get("cl")) is not None:
            self.hydrate_visible_snapshot_counts(cl.result_list)
            # Editing a shared folder does not grant publication rights over its crawls.
            for crawl in cl.result_list:
                crawl.sharing_readonly = not can_manage_sharing(crawl, request.user)
        return response

    def hydrate_visible_snapshot_counts(self, crawls):
        crawl_list = list(crawls)
        crawl_ids = [crawl.pk for crawl in crawl_list]
        if not crawl_ids:
            return
        counts = Snapshot.crawl_total_and_status_counts(
            crawl_ids,
            status=Snapshot.StatusChoices.SEALED,
            queryset=scoped_records(self.request.user, Snapshot.objects.all()),
        )
        for crawl in crawl_list:
            row = counts.get(str(crawl.pk), {})
            crawl.num_snapshots_cached = row.get("total", 0)
            crawl.first_snapshot_at_cached = row.get("first_created_at")
            crawl.snapshots_output_size_cached = row.get("output_size", 0)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("created_by", "persona", "schedule__template")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        self = copy(self)
        self.request = request
        self.crawl_admin_base_config = request.archivebox_config
        self.stop_reason_cache = {}
        crawl = self.get_object(request, object_id)
        if crawl:
            self.hydrate_visible_snapshot_counts([crawl])
        show_snapshots = crawl and can_view_snapshots(request)
        extra_context = {
            **(extra_context or {}),
            "crawl_stop_reason": self.stop_reason_for_crawl(crawl) if crawl else "",
            "snapshot_export_urls": build_snapshot_export_urls({"crawl_id": crawl.pk}) if show_snapshots and crawl is not None else {},
            "crawl_snapshots_changelist": self.snapshots_changelist(crawl) if show_snapshots else "",
        }
        if crawl and crawl.status in {
            Crawl.StatusChoices.QUEUED,
            Crawl.StatusChoices.STARTED,
            Crawl.StatusChoices.PAUSED,
        }:
            extra_context["progress_auto_expand"] = True
            extra_context["progress_endpoint"] = progress_endpoint("crawl", crawl.id)
        return super().change_view(request, object_id, form_url, extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        self.request = request
        return super().add_view(request, form_url, extra_context)

    def _defer_urls_editor(self, request, obj):
        # Use the same inline input budget as the Add page preview.
        return obj is not None and len(obj.urls or "") > 50_000 and request.GET.getlist("edit_urls") != ["1"]

    def get_fieldsets(self, request, obj=None) -> "_FieldsetSpec":
        fieldsets = self.fieldsets if obj else self.add_fieldsets
        assert fieldsets is not None
        fieldsets = self.config_fieldsets(request, fieldsets)
        if not self._defer_urls_editor(request, obj):
            return fieldsets
        link = "edit_urls_link" if self.has_change_permission(request, obj) else "view_urls_link"
        result = []
        for heading, options in fieldsets:
            fields = options.copy()
            fields["fields"] = tuple(link if field == "urls" else field for field in options["fields"])
            result.append((heading, fields))
        return result

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is None:
            return fields
        if self._defer_urls_editor(request, obj):
            return (*fields, "created_by", "edit_urls_link", "view_urls_link")
        return (*fields, "created_by")

    @admin.display(description="URLs")
    def edit_urls_link(self, obj):
        return format_html('<a href="?edit_urls=1">{}</a>', "Edit URLs")

    @admin.display(description="URLs")
    def view_urls_link(self, obj):
        return format_html('<a href="?edit_urls=1">{}</a>', "View URLs")

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<path:object_id>/snapshot/<path:snapshot_id>/delete/",
                self.admin_site.admin_view(self.delete_snapshot_view),
                name="crawls_crawl_snapshot_delete",
            ),
            path(
                "<path:object_id>/snapshot/<path:snapshot_id>/exclude-domain/",
                self.admin_site.admin_view(self.exclude_domain_view),
                name="crawls_crawl_snapshot_exclude_domain",
            ),
        ]
        custom_urls.append(
            path(
                "<path:object_id>/transfer-owner/",
                self.admin_site.admin_view(self.transfer_owner_view),
                name="crawls_crawl_transfer_owner",
            ),
        )
        return custom_urls + urls

    def transfer_owner_view(self, request, object_id):
        from django.contrib.auth import get_user_model

        from archivebox.workers.archive_jobs import enqueue_crawl_owner_transfer

        if not request.user.is_superuser:
            raise PermissionDenied
        crawl = get_object_or_404(Crawl, pk=object_id)
        if not self.has_change_permission(request, crawl):
            raise PermissionDenied
        if request.method == "GET":
            return TemplateResponse(
                request,
                "admin/crawls/crawl/transfer_owner.html",
                {**self.admin_site.each_context(request), "title": "Transfer Crawl ownership", "crawl": crawl},
            )
        if request.method != "POST":
            return HttpResponseNotAllowed(["GET", "POST"])
        owner = get_object_or_404(get_user_model(), username=request.POST.get("username", "").strip(), is_active=True)
        if "share_action" in request.POST:
            from archivebox.core.share_review import review_share

            if review := review_share(
                request,
                crawl.snapshot_set.all(),
                crawl.permissions,
                [(owner.pk, owner.get_username(), "New owner")],
            ):
                return review
        try:
            process = enqueue_crawl_owner_transfer(crawl, owner.pk)
        except ValidationError as error:
            return HttpResponseBadRequest(error.messages[0])
        if request.POST.get("return_to_admin"):
            messages.success(
                request,
                "Ownership transfer queued. The current owner will not change until the worker finishes moving the archive files.",
            )
            if "share_action" in request.POST:
                return JsonResponse({"redirect": reverse("admin:machine_process_change", args=[process.pk])})
            return redirect("admin:machine_process_change", process.pk)
        return JsonResponse({"process_id": str(process.pk), "status": process.status}, status=202)

    def get_actions(self, request, action_location=ActionLocation.CHANGE_LIST):
        actions = super().get_actions(request, action_location=action_location)
        actions.pop("delete_selected", None)
        return actions

    @admin.action(description="Delete", permissions=["delete"])
    def delete_selected_batched(self, request, queryset):
        """Delete crawls in a single transaction to avoid SQLite concurrency issues."""
        from django.db import transaction

        # A Crawl may have captures that have since changed hands. Django's
        # cascade collector checks their permissions on the normal delete form.
        if not request.user.is_superuser:
            from django.contrib.admin.actions import delete_selected

            return delete_selected(self, request, queryset)
        ids_to_delete = list(queryset.values_list("pk", flat=True))
        total = len(ids_to_delete)

        # Delete everything in a single atomic transaction
        with transaction.atomic():
            deleted_count, _ = Crawl.objects.filter(pk__in=ids_to_delete).delete()

        messages.success(request, f"Successfully deleted {total} crawls ({deleted_count} total objects including related records).")

    @admin.action(description="Pause", permissions=["change"])
    def pause_selected_crawls(self, request, queryset):
        # Admin changelist actions must stay set-based. Calling crawl.pause()
        # here fans out into per-crawl and per-snapshot writes and can
        # hold SQLite behind the request for minutes on large archives. The
        # Crawl row is the scheduler signal; the runner observes PAUSED and
        # owns child-row lifecycle work.
        paused = queryset.exclude(status__in=Crawl.INACTIVE_STATES).update(
            status=Crawl.StatusChoices.PAUSED,
            retry_at=RETRY_AT_MAX,
            modified_at=timezone.now(),
        )
        if paused:
            messages.success(request, f"Paused {paused} crawl(s). The runner will stop scheduling new work on the next sweep.")
        else:
            messages.warning(request, "No active crawls were selected to pause.")

    @admin.action(description="Resume", permissions=["change"])
    def resume_selected_crawls(self, request, queryset):
        now = timezone.now()
        # Requeue paused children before changing their parents' eligibility.
        # Keep both writes atomic and the selected IDs in SQL: select-all may
        # span more crawls than SQLite permits bound parameters. Scheduling
        # preserves capture history; the runner restarts each interrupted
        # snapshot's hooks, which may overwrite their previous output.
        with transaction.atomic():
            paused_crawls = queryset.filter(status=Crawl.StatusChoices.PAUSED).order_by().values("pk")
            Snapshot.objects.filter(crawl_id__in=paused_crawls, status=Snapshot.StatusChoices.PAUSED).update(
                status=Snapshot.StatusChoices.QUEUED,
                retry_at=now,
                modified_at=now,
            )
            resumed = queryset.filter(status__in=Crawl.INACTIVE_STATES).update(
                status=Crawl.StatusChoices.QUEUED,
                retry_at=now,
                modified_at=now,
            )
        if resumed:
            messages.success(request, f"Resumed {resumed} crawl(s). The runner will pick them up on the next sweep.")
        else:
            messages.warning(request, "No paused or sealed crawls were selected to resume.")

    @admin.action(description="Seal", permissions=["change"])
    def seal_selected_crawls(self, request, queryset):
        now = timezone.now()
        crawl_ids = list(queryset.exclude(status=Crawl.StatusChoices.SEALED).values_list("pk", flat=True))
        if not crawl_ids:
            messages.warning(request, "No unsealed crawls were selected to seal.")
            return

        Snapshot.objects.filter(
            crawl_id__in=crawl_ids,
            status__in=Snapshot.OPEN_STATES,
        ).filter(
            Q(retry_at__isnull=True) | Q(retry_at__gt=now),
        ).update(
            retry_at=now,
            modified_at=now,
        )
        sealed = (
            Crawl.objects.filter(pk__in=crawl_ids)
            .exclude(status=Crawl.StatusChoices.SEALED)
            .update(
                status=Crawl.StatusChoices.SEALED,
                retry_at=now,
                modified_at=now,
            )
        )
        messages.success(request, f"Sealed {sealed} crawl(s). The runner will finish cleanup on the next sweep.")

    @admin.action(description="Permissions ▾", permissions=["change"])
    def set_crawl_permissions(self, request, queryset):
        return self.set_bulk_visibility(request, queryset, self.update_crawl_permissions)

    def update_crawl_permissions(self, queryset, permissions):
        now = timezone.now()
        updated = 0
        batch = []
        crawls_to_update = []
        for crawl in queryset.only("id", "config", "permissions").order_by("pk").paged_iterator(chunk_size=500):
            old_permissions = crawl.permissions
            config = dict(crawl.config or {})
            config["PERMISSIONS"] = permissions
            crawl.config = config
            crawl.modified_at = now
            crawls_to_update.append((crawl, old_permissions))
            batch.append(crawl)
            if len(batch) >= 500:
                Crawl.objects.bulk_update(batch, ["config", "modified_at"], batch_size=500)
                updated += len(batch)
                batch.clear()
        if batch:
            Crawl.objects.bulk_update(batch, ["config", "modified_at"], batch_size=500)
            updated += len(batch)
        for crawl, old_permissions in crawls_to_update:
            crawl.update_child_snapshot_permissions(old_permissions, permissions)
        return updated

    @action(label="Recrawl", description="Create a new crawl with the same settings", methods=("POST",))
    def recrawl(self, request, obj):
        """Duplicate this crawl as a new crawl with the same URLs and settings."""

        # Validate URLs (required for crawl to start)
        if not obj.urls:
            messages.error(request, "Cannot recrawl: original crawl has no URLs.")
            return redirect("admin:crawls_crawl_change", obj.id)

        if not self.has_add_permission(request) or not self.has_view_permission(request, obj):
            raise PermissionDenied
        new_crawl = Crawl.create_scheduler_row(
            urls=obj.urls,
            folder_id=obj.folder_id,
            max_depth=obj.max_depth,
            tags_str=obj.tags_str,
            config=obj.config,
            schedule=obj.schedule,
            label=f"{obj.label} (recrawl)" if obj.label else "",
            notes=obj.notes,
            created_by=request.user,
            status=Crawl.StatusChoices.QUEUED,
            retry_at=timezone.now(),
        )

        messages.success(request, f"Created new crawl {new_crawl.id} with the same settings. It will start processing shortly.")

        return redirect("admin:crawls_crawl_change", new_crawl.id)

    def stop_reason_for_crawl(self, obj):
        if obj.pk in self.stop_reason_cache:
            return self.stop_reason_cache[obj.pk]

        if obj.is_paused:
            reason = "paused"
        elif obj.status == Crawl.StatusChoices.SEALED:
            # Sealing also ends queued work that hit a cap. Neither elapsed
            # time since the crawl nor every child being sealed records why.
            reason = "sealed" if obj.num_snapshots_cached else "no_viable_urls"
        else:
            output_dir = obj.output_dir
            reason = obj.limit_stop_reason(
                config=self.limit_config_for_crawl(obj, output_dir),
                output_dir=output_dir,
                num_snapshots=obj.num_snapshots_cached,
                first_snapshot_at=obj.first_snapshot_at_cached,
                total_output_size=obj.snapshots_output_size_cached,
            )
        self.stop_reason_cache[obj.pk] = reason
        return reason

    def limit_config_for_crawl(self, obj, output_dir):
        from archivebox.config.common import get_request_config

        # Crawls share this request's Machine row; resolving each listed
        # crawl's limits must not re-fetch the same config for every row.
        get_request_config(self.request)
        machine = getattr(self.request, "_archivebox_config_machine", None)
        return get_config(crawl=obj, machine=machine).for_crawl_runtime(
            crawl=obj,
            persona=obj.resolve_persona(),
            crawl_output_dir=output_dir,
        )

    @admin.display(description="Status", ordering="status")
    def status_with_stop_reason(self, obj):
        status = "PAUSED" if obj.is_paused else str(obj.status or "").upper()
        reason = self.stop_reason_for_crawl(obj) if obj.is_paused or obj.status == Crawl.StatusChoices.SEALED else ""
        if reason and reason != "sealed":
            reason_label = reason.removeprefix("crawl_").replace("_", " ")
            return format_html(
                '<span class="crawl-status-group"><span class="crawl-status crawl-status--{}">{}</span><span class="crawl-status-reason crawl-status-reason--{}">{}</span></span>',
                obj.status,
                status,
                reason,
                reason_label,
            )
        return format_html('<span class="crawl-status crawl-status--{}">{}</span>', obj.status, status)

    @admin.display(description="ID", ordering="id")
    def short_id(self, obj):
        from archivebox.core.sidebar_crawls import _crawl_name

        name = _crawl_name({"pk": obj.pk, "label": obj.label, "seed": obj.urls[:512]})
        return format_html('<a href="{}" data-crawl-name="{}">{}</a>', obj.admin_change_url, name, str(obj.pk)[-8:])

    @admin.display(description="Owner", ordering="created_by")
    def owner(self, obj):
        return obj.created_by

    @admin.display(description="Depth", ordering="max_depth")
    def depth(self, obj):
        return obj.max_depth

    @admin.display(description="Pause")
    def pause_resume_control(self, obj):
        if obj.is_paused or obj.status == Crawl.StatusChoices.SEALED:
            reason = "paused" if obj.is_paused else (self.stop_reason_for_crawl(obj) or "sealed")
            return format_html(
                '<button type="button" class="button crawl-resume-row" data-crawl-id="{}" title="Resume crawl. Stop reason: {}">Resume</button>',
                obj.pk,
                reason,
            )
        return format_html(
            '<button type="button" class="button crawl-pause-row" data-crawl-id="{}" title="Pause crawl">Pause</button>',
            obj.pk,
        )

    @admin.display(description="Notes")
    def notes_preview(self, obj):
        return format_html('<div class="crawl-list-notes">{}</div>', obj.notes) if obj.notes else None

    @admin.display(description="Snapshots")
    def num_total_snapshots(self, obj):
        return obj.num_snapshots_cached

    @admin.display(description="Snapshots")
    def snapshots_changelist(self, obj):
        request = self.request
        # The embedded snapshot list treats unknown query parameters as model
        # filters. Leave overrides on the crawl URL for the editor alone.
        form_keys = {key for key in request.GET if key == "edit_urls" or key in config_field_metadata()}
        if form_keys:
            request = copy(request)
            params = request.GET.copy()
            for key in form_keys:
                params.pop(key)
            setattr(request, "GET", params)
        snapshot_admin = cast("SnapshotAdmin", self.admin_site.get_model_admin(Snapshot))
        return snapshot_admin.render_embedded_changelist(request, {"crawl_id": str(obj.pk)})

    def delete_snapshot_view(self, request: HttpRequest, object_id: str, snapshot_id: str):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        crawl = get_object_or_404(Crawl, pk=object_id)
        snapshot = get_object_or_404(Snapshot, pk=snapshot_id, crawl=crawl)

        if not self.has_change_permission(request, crawl) or not self.admin_site.get_model_admin(Snapshot).has_delete_permission(
            request,
            snapshot,
        ):
            raise PermissionDenied
        # Snapshot.delete stops running hooks after closing admission.
        removed_urls = crawl.prune_url(snapshot.url)
        snapshot.delete()
        return JsonResponse(
            {
                "ok": True,
                "snapshot_id": str(snapshot.id),
                "removed_urls": removed_urls,
            },
        )

    def exclude_domain_view(self, request: HttpRequest, object_id: str, snapshot_id: str):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        crawl = get_object_or_404(Crawl, pk=object_id)
        snapshot = get_object_or_404(Snapshot, pk=snapshot_id, crawl=crawl)
        if not self.has_change_permission(request, crawl) or not self.admin_site.get_model_admin(Snapshot).has_change_permission(
            request,
            snapshot,
        ):
            raise PermissionDenied
        result = crawl.exclude_domain(snapshot.url)
        return JsonResponse(
            {
                "ok": True,
                **result,
            },
        )

    @admin.display(description="Schedule", ordering="schedule")
    def schedule_str(self, obj):
        if not obj.schedule:
            return mark_safe("<i>None</i>")
        return format_html('<a href="{}">{}</a>', obj.schedule.admin_change_url, obj.schedule)

    @admin.display(description="URLs", ordering="urls")
    def urls_preview(self, obj):
        first_url = next((line.strip() for line in (obj.urls or "").splitlines() if line.strip() and not line.strip().startswith("#")), "")
        return first_url[:80] + "..." if len(first_url) > 80 else first_url

    @admin.display(description="URLs")
    def urls_editor(self, obj):
        """Editor for crawl URLs."""
        widget_id = f"crawl_urls_{obj.pk}"

        # Escape for safe HTML embedding
        escaped_urls = (obj.urls or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

        # Count lines for auto-expand logic
        line_count = len((obj.urls or "").split("\n"))
        uri_rows = min(max(3, line_count), 10)

        html = f'''
        <div id="{widget_id}_container" style="max-width: 900px;">
            <!-- URLs input -->
            <div style="margin-bottom: 12px;">
                <label style="font-weight: bold; display: block; margin-bottom: 4px;">URLs (one per line):</label>
                <textarea id="{widget_id}_urls"
                          style="width: 100%; font-family: monospace; font-size: 13px;
                                 padding: 8px; border: 1px solid light-dark(#ccc, var(--line)); border-radius: 4px;
                                 resize: vertical;"
                          rows="{uri_rows}"
                          placeholder="https://example.com&#10;https://example2.com&#10;# Comments start with #"
                          readonly>{escaped_urls}</textarea>
                <p style="color: light-dark(#666, var(--muted)); font-size: 12px; margin: 4px 0 0 0;">
                    {line_count} URL{"s" if line_count != 1 else ""} · Note: URLs displayed here for reference only
                </p>
            </div>
        </div>
        '''
        return mark_safe(html)


class CrawlScheduleAdminForm(forms.ModelForm):
    class Meta:
        model = CrawlSchedule
        fields = "__all__"
        widgets = {"schedule": ScheduleWidget()}


class CrawlScheduleAdmin(ScopedAdminMixin, BaseModelAdmin):
    diagram_lookups = ("template__persona_id",)
    form = CrawlScheduleAdminForm
    list_display = ("id", "created_at", "created_by", "label", "notes", "template_str", "crawls", "num_crawls", "num_snapshots")
    sort_fields = ("id", "created_at", "created_by", "label", "notes", "template_str")
    search_fields = ("id", "created_by__username", "label", "notes", "schedule", "template__id", "template__urls")

    readonly_fields = ("created_at", "modified_at", "crawls", "snapshots", "destination_folder")
    autocomplete_fields = ("template", "created_by")

    fieldsets = (
        (
            "Schedule Info",
            {
                "fields": ("label", "notes"),
                "classes": ("card",),
            },
        ),
        (
            "Configuration",
            {
                "fields": ("is_enabled", "schedule", "template", "destination_folder"),
                "classes": ("card",),
            },
        ),
        (
            "Metadata",
            {
                "fields": ("created_by", "created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
        (
            "Crawl Jobs",
            {
                "fields": ("crawls",),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Snapshots",
            {
                "fields": ("snapshots",),
                "classes": ("card", "wide"),
            },
        ),
    )

    list_filter = ("created_by",)
    ordering = ("-created_at",)
    list_per_page = 100
    actions = ("delete_selected",)

    @admin.display(description="Folder")
    def destination_folder(self, obj):
        if not obj or not obj.template_id:
            return "No folder"
        folder = obj.template.folder
        return format_html('<a href="{}">{}</a>', obj.template.admin_change_url, folder or "No folder")

    def changelist_view(self, request, extra_context=None):
        self = copy(self)
        self.request = request
        return super().changelist_view(request, extra_context)

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related("created_by", "template")
        # The edit form has its own bounded previews. Only the list renders
        # and sorts by these two totals.
        if not request.resolver_match or request.resolver_match.url_name != "crawls_crawlschedule_changelist":
            return queryset
        crawl_counts = (
            scoped_records(request.user, Crawl.objects.filter(schedule_id=OuterRef("pk")))
            .order_by()
            .values("schedule_id")
            .annotate(total=Count("*"))
        )
        snapshot_counts = (
            scoped_records(request.user, Snapshot.objects.filter(crawl__schedule_id=OuterRef("pk")))
            .order_by()
            .values("crawl__schedule_id")
            .annotate(total=Count("*"))
        )
        return queryset.annotate(
            # Scalar counts avoid joining/grouping the entire snapshot table
            # and leave the paginator's schedule count independent of snapshots.
            crawl_count=Coalesce(Subquery(crawl_counts.values("total"), output_field=IntegerField()), 0),
            snapshot_count=Coalesce(Subquery(snapshot_counts.values("total"), output_field=IntegerField()), 0),
        )

    def change_view(self, request, object_id, form_url="", extra_context=None):
        self = copy(self)
        self.request = request
        from django.db import router
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        if request.method != "POST":
            return super().change_view(request, object_id, form_url, extra_context)
        # Reserve the SQLite writer before Django's admin transaction reads.
        with sqlite_immediate_transaction_mode(router.db_for_write(self.model)):
            return super().change_view(request, object_id, form_url, extra_context)

    def add_view(self, request, form_url="", extra_context=None):
        return redirect("/add/#schedule")

    def get_fieldsets(self, request, obj=None) -> "_FieldsetSpec":
        assert self.fieldsets is not None
        if obj is None:
            return tuple(fieldset for fieldset in self.fieldsets if fieldset[0] not in {"Crawl Jobs", "Snapshots"})
        hidden = set()
        if not can_view_snapshots(request):
            hidden.add("Snapshots")
        if not self.admin_site.get_model_admin(Crawl).has_view_or_change_permission(request):
            hidden.add("Crawl Jobs")
        return tuple(section for section in self.fieldsets if section[0] not in hidden)

    def get_list_display(self, request):
        hidden = set()
        if not can_view_snapshots(request):
            hidden.add("num_snapshots")
        if not self.admin_site.get_model_admin(Crawl).has_view_or_change_permission(request):
            hidden.update(("crawls", "template_str", "num_crawls"))
        return tuple(field for field in super().get_list_display(request) if field not in hidden)

    def save_model(self, request, obj, form, change):
        if not obj.created_by_id and request.user.is_authenticated:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Template", ordering="template")
    def template_str(self, obj):
        return format_html('<a href="{}">{}</a>', obj.template.admin_change_url, obj.template)

    @admin.display(description="# Crawl Jobs", ordering="crawl_count")
    def num_crawls(self, obj):
        count = obj.__dict__.get("crawl_count")
        if count is None:
            count = queryset_page_count(scoped_records(self.request.user, obj.crawl_set.all()))
        return count

    @admin.display(description="# Snapshots", ordering="snapshot_count")
    def num_snapshots(self, obj):
        count = obj.__dict__.get("snapshot_count")
        if count is None:
            count = queryset_page_count(scoped_records(self.request.user, Snapshot.objects.filter(crawl__schedule=obj)))
        return count

    @admin.display(description="Crawl Jobs")
    def crawls(self, obj):
        return format_html_join(
            "<br/>",
            ' - <a href="{}">{}</a>',
            (
                (crawl.admin_change_url, crawl)
                for crawl in scoped_records(self.request.user, obj.crawl_set.all()).order_by("-created_at")[:20]
            ),
        ) or mark_safe("<i>No Crawl Jobs yet...</i>")

    def snapshots(self, obj):
        crawl_ids = obj.crawl_set.values_list("pk", flat=True)
        return render_snapshots_list(
            Snapshot.objects.filter(crawl_id__in=crawl_ids),
            request=self.request,
            prefix="schedule_snapshots",
        )


def register_admin(admin_site):
    admin_site.register(Crawl, CrawlAdmin)
    admin_site.register(CrawlSchedule, CrawlScheduleAdmin)
