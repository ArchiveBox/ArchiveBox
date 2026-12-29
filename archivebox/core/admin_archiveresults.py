__package__ = "archivebox.core"

import html
import json
import shlex
from copy import copy
from functools import reduce
from itertools import islice
from operator import and_
from urllib.parse import quote

from django.contrib import admin
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.views.main import ChangeList
from django.core.exceptions import PermissionDenied, SuspiciousOperation, ValidationError
from django.db.models import Min, Prefetch, Q, TextField
from django.db.models.functions import Cast
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, resolve, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.text import smart_split

from archivebox.core.admin_permissions import ScopedAdminMixin
from archivebox.base_models.admin import BaseModelAdmin
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.permissions import PERMISSIONS_PRIVATE, get_snapshot_permissions, is_superuser, require_superuser, scoped_records
from archivebox.core.routes_util import (
    build_snapshot_detail_url,
    build_snapshot_files_url,
    build_snapshot_url,
    build_snapshot_zip_url,
    get_snapshot_output_anchor,
)
from archivebox.core.widgets import InlineTagEditorWidget
from archivebox.crawls.models import Crawl
from archivebox.machine.env_util import env_to_shell_exports
from archivebox.machine.models import Process
from archivebox.misc.logging_util import printable_filesize
from archivebox.misc.paginators import AcceleratedPaginator, snapshot_page
from archivebox.plugins.discovery import get_plugin_catalog, get_plugin_icon, get_plugin_name
from archivebox.plugins.documentation import get_plugin_documentation
from archivebox.plugins.views import LIVE_PLUGIN_BASE_URL


def _get_replay_source_url(result: ArchiveResult) -> str:
    process = result.process_record
    return str((process.url if process else None) or result.snapshot.url or "")


def build_abx_dl_display_command(result: ArchiveResult) -> str:
    source_url = _get_replay_source_url(result)
    plugin_name = str(result.plugin or "").strip()
    cmd = ["abx-dl"]
    if plugin_name:
        cmd.append(f"--plugins={plugin_name}")
    if source_url:
        cmd.append(source_url)
    return shlex.join(cmd)


def build_abx_dl_replay_command(result: ArchiveResult, config=None) -> str:
    display_command = build_abx_dl_display_command(result)
    process = result.process
    env_items = env_to_shell_exports(process.env if process else {})
    if config is not None:
        result.snapshot._runtime_config = config
    snapshot_dir = shlex.quote(str(result.pwd or result.snapshot_dir))
    if env_items:
        return f"cd {snapshot_dir}; env {env_items} {display_command}"
    return f"cd {snapshot_dir}; {display_command}"


def get_plugin_admin_url(plugin_name: str) -> str:
    from archivebox.plugins.discovery import BUILTIN_PLUGINS_DIR, USER_PLUGINS_DIR, iter_plugin_dirs

    plugin_dir = next((path.resolve() for path in iter_plugin_dirs() if path.name == plugin_name), None)
    if plugin_dir:
        builtin_root = BUILTIN_PLUGINS_DIR.resolve()
        if plugin_dir.is_relative_to(builtin_root):
            return f"{LIVE_PLUGIN_BASE_URL}builtin.{quote(plugin_name)}/"

        user_root = USER_PLUGINS_DIR.resolve()
        if plugin_dir.is_relative_to(user_root):
            return f"{LIVE_PLUGIN_BASE_URL}user.{quote(plugin_name)}/"

    return f"{LIVE_PLUGIN_BASE_URL}builtin.{quote(plugin_name)}/"


def get_process_link_label(process) -> str:
    if process.pid:
        return str(process.pid)
    return str(process.id)[-8:]


def render_archiveresults_list(archiveresults_qs, config=None, can_delete=False):
    """Render every result so sorting in the browser covers the whole snapshot."""

    results = list(
        # The snapshot admin prefetches only summary fields. Clear that
        # projection before joining the process and loading result details.
        archiveresults_qs.defer(None)
        .order_by("plugin")
        .select_related(
            "snapshot",
            "snapshot__crawl",
            "snapshot__crawl__created_by",
            "process",
            "process__machine",
            # cmd_version reads process.binary: one query per row without this.
            "process__binary",
        )
        # The table never shows hook output, machine telemetry, or a crawl's
        # seed list; those columns made this query most of the page's time.
        .defer(
            "process__env",
            "process__stdout",
            "process__stderr",
            "process__machine__stats",
            "process__machine__config",
            "snapshot__crawl__urls",
            "snapshot__crawl__notes",
        ),
    )

    if not results:
        return mark_safe(
            '<div style="color: light-dark(#64748b, var(--muted)); font-style: italic; padding: 16px 0;">No Archive Results yet...</div>',
        )

    # Status colors
    status_colors = {
        "succeeded": ("light-dark(#166534, #81d7aa)", "light-dark(#dcfce7, #203e34)"),  # green
        "failed": ("light-dark(#991b1b, #ff9996)", "light-dark(#fee2e2, #48282e)"),  # red
        "queued": ("light-dark(#6b7280, var(--muted))", "light-dark(#f3f4f6, var(--base))"),  # gray
        "started": ("light-dark(#92400e, #edd195)", "light-dark(#fef3c7, #403520)"),  # amber
        "paused": ("light-dark(#1d4ed8, var(--blue))", "light-dark(#dbeafe, var(--selected))"),  # blue
        "backoff": ("light-dark(#92400e, #edd195)", "light-dark(#fef3c7, #403520)"),
        "skipped": ("light-dark(#475569, var(--muted))", "light-dark(#f1f5f9, var(--base))"),
        "noresults": ("light-dark(#475569, var(--muted))", "light-dark(#f1f5f9, var(--base))"),
    }

    rows = []
    delete_url = html.escape(reverse("admin:core_archiveresult_changelist"), quote=True)
    for idx, result in enumerate(results):
        status = result.status or "queued"
        color, bg = status_colors.get(status, ("light-dark(#6b7280, var(--muted))", "light-dark(#f3f4f6, var(--base))"))
        output_files = result.output_files or {}
        if isinstance(output_files, (dict, list, tuple, set)):
            output_file_count = len(output_files)
        elif isinstance(output_files, str):
            try:
                parsed = json.loads(output_files)
                output_file_count = len(parsed) if isinstance(parsed, (dict, list, tuple, set)) else 0
            except (TypeError, ValueError):
                output_file_count = 0
        else:
            output_file_count = 0
        output_size = int(result.output_size or 0)
        output_size_display = html.escape(printable_filesize(output_size))

        # Get plugin icon
        icon = get_plugin_icon(result.plugin)

        # Keep each timestamp component intact while allowing one wrap between them.
        if result.end_ts:
            end_time = (
                f'<span style="white-space: nowrap;">{result.end_ts:%Y-%m-%d}</span>'
                f'<wbr> <span style="white-space: nowrap;">{result.end_ts:%H:%M:%S}</span>'
            )
        else:
            end_time = "-"

        process = result.process_record
        process_display = "-"
        if process:
            process_url = html.escape(reverse("admin:machine_process_change", args=[process.id]), quote=True)
            process_label = html.escape(get_process_link_label(process), quote=True)
            process_display = f'''
                <a href="{process_url}"
                   style="color: light-dark(#2563eb, var(--blue)); text-decoration: none; font-family: ui-monospace, monospace; font-size: 12px;"
                   title="View process">{process_label}</a>
            '''

        machine_display = "-"
        if process and process.machine_id:
            machine_url = html.escape(reverse("admin:machine_machine_change", args=[process.machine_id]), quote=True)
            machine_label = html.escape(str(process.machine.hostname or ""), quote=True)
            machine_display = f'''
                <a href="{machine_url}"
                   style="color: light-dark(#2563eb, var(--blue)); text-decoration: none; font-size: 12px;"
                   title="View machine">{machine_label}</a>
            '''

        # Truncate output for display
        full_output_raw = result.output_str_for_display() or "-"
        output_display_raw = full_output_raw[:60]
        if len(full_output_raw) > 60:
            output_display_raw += "..."
        full_output = html.escape(full_output_raw)
        output_display = html.escape(output_display_raw)

        display_cmd = build_abx_dl_display_command(result)
        cmd_str_escaped = html.escape(display_cmd)
        command_url = html.escape(reverse("admin:core_archiveresult_replay_command", args=[result.pk]), quote=True)

        # Build output link - use embed_path() which checks output_files first
        embed_path = result.embed_path()
        snapshot_id = str(result.snapshot_id)
        if embed_path and result.status == "succeeded":
            output_link = build_snapshot_url(snapshot_id, embed_path, config=config)
        else:
            output_link = build_snapshot_detail_url(result.snapshot, config=config)
        output_link_attr = html.escape(output_link, quote=True)

        # Get version - try cmd_version field
        version = html.escape(str(result.cmd_version if result.cmd_version else "-"), quote=True)
        plugin_text = html.escape(str(result.plugin or ""), quote=True)
        status_text = html.escape(str(status), quote=True)
        pwd_text = html.escape(str(result.pwd or "-"), quote=True)

        # Unique ID for this row's expandable output
        row_id = f"output_{idx}_{str(result.id)[:8]}"
        delete_button = ""
        if can_delete:
            delete_button = f'''
                <button type="button" data-archive-result-ids="{result.id}" data-delete-url="{delete_url}"
                        title="Delete this output">×</button>
            '''

        rows.append(f'''
            <tr data-output-size="{output_size}" style="border-bottom: 1px solid light-dark(#f1f5f9, var(--line)); transition: background 0.15s;" onmouseover="this.style.background='light-dark(#f8fafc, var(--base))'" onmouseout="this.style.background='transparent'">
                <td style="white-space: nowrap;">
                    <a href="{reverse("admin:core_archiveresult_change", args=[result.id])}"
                       style="color: light-dark(#2563eb, var(--blue)); text-decoration: none; font-family: ui-monospace, monospace; font-size: 11px;"
                       title="View/edit archive result">
                        <code>{str(result.id)[-8:]}</code>
                    </a>
                </td>
                <td style="white-space: nowrap;">
                    <span style="display: inline-block; padding: 2px 8px; border-radius: 12px;
                                 font-size: 11px; font-weight: 600; text-transform: uppercase;
                                 color: {color}; background: {bg};">{status_text}</span>
                </td>
                <td style="white-space: nowrap; font-size: 16px;" title="{plugin_text}">
                    {icon}
                </td>
                <td class="archive-results-plugin" style="font-weight: 500; color: light-dark(#334155, var(--ink));">
                        <a href="{output_link_attr}" target="_blank"
                           style="color: light-dark(#334155, var(--ink)); text-decoration: none;"
                       title="View output fullscreen"
                       onmouseover="this.style.color='light-dark(#2563eb, var(--blue))'; this.style.textDecoration='underline';"
                       onmouseout="this.style.color='light-dark(#334155, var(--ink))'; this.style.textDecoration='none';">
                        {plugin_text}
                    </a>
                </td>
                <td class="archive-results-output" style="max-width: 280px;">
                    <button type="button" aria-controls="{row_id}" aria-expanded="false" title="Details &amp; Output"
                            style="display: block; max-width: 280px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">
                        {output_display}
                    </button>
                </td>
                <td class="archive-results-files" style="color: light-dark(#64748b, var(--muted)); font-size: 12px; text-align: right;">
                    {output_file_count}
                </td>
                <td class="archive-results-size" style="color: light-dark(#64748b, var(--muted)); font-size: 12px; text-align: right; white-space: nowrap;">
                    {output_size_display}
                </td>
                <td class="archive-results-completed" style="color: light-dark(#64748b, var(--muted)); font-size: 12px;">
                    {end_time}
                </td>
                <td style="white-space: nowrap;">
                    {process_display}
                </td>
                <td style="white-space: nowrap;">
                    {machine_display}
                </td>
                <td style="white-space: nowrap; font-family: ui-monospace, monospace; font-size: 11px; color: light-dark(#64748b, var(--muted));">
                    {version}
                </td>
                <td class="archive-results-actions-cell">
                    <div class="archive-results-actions">
                        <a href="{output_link_attr}" target="_blank"
                           title="View output">📄</a>
                        <a href="{reverse("admin:core_archiveresult_change", args=[result.id])}"
                           title="Edit">✏️</a>
                        {delete_button}
                    </div>
                </td>
            </tr>
            <tr id="{row_id}" hidden>
                <td colspan="12">
                    <div style="padding: 10px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 6px; max-height: 200px; overflow: auto;">
                        <div style="font-size: 11px; color: light-dark(#64748b, var(--muted)); margin-bottom: 8px;">
                            <span style="margin-right: 16px;"><b>ID:</b> <code>{result.id!s}</code></span>
                            <span style="margin-right: 16px;"><b>Version:</b> <code>{version}</code></span>
                            <span style="margin-right: 16px;"><b>PWD:</b> <code>{pwd_text}</code></span>
                        </div>
                        <div style="font-size: 11px; color: light-dark(#64748b, var(--muted)); margin-bottom: 8px;">
                            <b>Output:</b>
                        </div>
                        <pre style="margin: 0; padding: 8px; background: #1e293b; border-radius: 4px; color: #e2e8f0; font-size: 12px; white-space: pre-wrap; word-break: break-all; max-height: 120px; overflow: auto;">{full_output}</pre>
                        <div style="font-size: 11px; color: light-dark(#64748b, var(--muted)); margin-top: 8px;">
                            <b>Command:</b>
                        </div>
                        <div style="position: relative; margin: 0; padding: 8px 56px 8px 8px; background: #1e293b; border-radius: 4px;">
                            <button type="button"
                                    data-command-url="{command_url}"
                                    style="position: absolute; top: 50%; transform: translateY(-50%); right: 6px; margin: 0; padding: 2px 8px; border: 0; border-radius: 4px; background: #334155; color: #e2e8f0; font-size: 11px; cursor: pointer;">
                                Copy
                            </button>
                            <code title="{cmd_str_escaped}" style="display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #e2e8f0; font-size: 11px;">{cmd_str_escaped}</code>
                        </div>
                    </div>
                </td>
            </tr>
        ''')

    return mark_safe(f"""
        <div style="border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 8px; overflow-x: auto; overflow-y: hidden; background: var(--paper); width: 100%;">
            <table class="archive-results-table" style="width: 100%; min-width: 1100px; border-collapse: collapse; font-size: 14px;">
                <thead>
                    <tr style="background: light-dark(#f8fafc, var(--base)); border-bottom: 2px solid light-dark(#e2e8f0, var(--line));">
                        <th><button type="button">Details</button></th>
                        <th><button type="button">Status</button></th>
                        <th style="width: 24px;"></th>
                        <th class="archive-results-plugin" aria-sort="ascending"><button type="button">Plugin</button></th>
                        <th class="archive-results-output"><button type="button">Output</button></th>
                        <th class="archive-results-files"><button type="button">Files</button></th>
                        <th class="archive-results-size">
                            <button type="button" data-output-size-sort>Size</button>
                        </th>
                        <th class="archive-results-completed"><button type="button">Completed</button></th>
                        <th><button type="button">Process</button></th>
                        <th><button type="button">Machine</button></th>
                        <th><button type="button">Version</button></th>
                        <th class="archive-results-actions-cell">Actions</th>
                    </tr>
                </thead>
                <tbody>
                    {"".join(rows)}
                </tbody>
            </table>
        </div>
    """)


class ArchiveResultInline(admin.TabularInline):
    name = "Archive Results"
    model = ArchiveResult
    parent_model = Snapshot
    extra = 0
    sort_fields = ("end_ts", "plugin", "output_str", "status", "cmd_version")
    readonly_fields = ("id", "result_id", "completed", "command", "version")
    fields = ("start_ts", "end_ts", *readonly_fields, "plugin", "cmd", "cmd_version", "pwd", "status", "output_str")
    ordering = ("end_ts",)
    show_change_link = True

    def get_parent_object_from_request(self, request):
        resolved = resolve(request.path_info)
        try:
            return self.parent_model.objects.get(pk=resolved.kwargs["object_id"])
        except (self.parent_model.DoesNotExist, ValidationError):
            return None

    @admin.display(
        description="Completed",
        ordering="end_ts",
    )
    def completed(self, obj):
        return format_html('<p style="white-space: nowrap">{}</p>', obj.end_ts.strftime("%Y-%m-%d %H:%M:%S"))

    def result_id(self, obj):
        return format_html(
            '<a href="{}"><code style="font-size: 10px">[{}]</code></a>',
            reverse("admin:core_archiveresult_change", args=(obj.id,)),
            str(obj.id)[:8],
        )

    def command(self, obj):
        return format_html("<small><code>{}</code></small>", " ".join(obj.cmd or []))

    def version(self, obj):
        return format_html("<small><code>{}</code></small>", obj.cmd_version or "-")

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)
        snapshot = self.get_parent_object_from_request(request)
        base_fields = getattr(formset, "form").base_fields
        snapshot_output_dir = str(snapshot.output_dir) if snapshot else ""

        # formset.form.base_fields['id'].widget = formset.form.base_fields['id'].hidden_widget()

        # default values for new entries
        base_fields["status"].initial = "succeeded"
        base_fields["start_ts"].initial = timezone.now()
        base_fields["end_ts"].initial = timezone.now()
        base_fields["cmd_version"].initial = "-"
        base_fields["pwd"].initial = snapshot_output_dir
        base_fields["cmd"].initial = '["-"]'
        base_fields["output_str"].initial = "Manually recorded cmd output..."

        if obj is not None:
            # hidden values for existing entries and new entries
            base_fields["start_ts"].widget = base_fields["start_ts"].hidden_widget()
            base_fields["end_ts"].widget = base_fields["end_ts"].hidden_widget()
            base_fields["cmd"].widget = base_fields["cmd"].hidden_widget()
            base_fields["pwd"].widget = base_fields["pwd"].hidden_widget()
            base_fields["cmd_version"].widget = base_fields["cmd_version"].hidden_widget()
        return formset

    def get_readonly_fields(self, request, obj=None):
        if obj is not None:
            return self.readonly_fields
        else:
            return []


class ArchiveResultChangeList(ChangeList):
    def get_results(self, request):
        from django.contrib.admin.options import IncorrectLookupParameters
        from archivebox.progressmonitor.collection import snapshot_list_count

        start = (self.page_num - 1) * self.list_per_page
        size = self.list_max_show_all if self.show_all else self.list_per_page
        queryset_ids = self.queryset.values_list("pk", flat=True)
        root_ids = self.root_queryset.values_list("pk", flat=True)
        page_ids = snapshot_page(
            queryset_ids,
            base_queryset=root_ids,
            start=0 if self.show_all else start,
            size=size + 1,
        )
        if self.show_all and len(page_ids) > size:
            self.show_all = False
            size = self.list_per_page
            page_ids = snapshot_page(queryset_ids, base_queryset=root_ids, start=start, size=size + 1) if start else page_ids[: size + 1]
        elif self.show_all:
            start = 0
            self.page_num = 1
        if not page_ids and start:
            raise IncorrectLookupParameters
        observed = start + len(page_ids)
        self.result_count_exact = len(page_ids) <= size
        self.queryset.query._archivebox_count_hint = observed
        super().get_results(request)
        # Sort only IDs, then load payloads and related rows for this page.
        rows = {row.pk: row for row in self.queryset.filter(pk__in=page_ids[:size]).order_by()}
        self.result_list = [rows[pk] for pk in page_ids[:size] if pk in rows]
        summary = None if self.result_count_exact else snapshot_list_count(self.queryset)
        self.display_result_count = max(observed, summary["count"]) if summary else observed
        self.result_count_cached = summary is not None
        self.next_page_url = self.get_query_string({"p": self.page_num + 1}, remove=["all"]) if len(page_ids) > size else None
        self.previous_page_url = self.get_query_string({"p": self.page_num - 1}, remove=["all"]) if self.page_num > 1 else None


class ArchiveResultAdmin(ScopedAdminMixin, BaseModelAdmin):
    diagram_lookups = ("snapshot__crawl_id", "snapshot__crawl__persona_id", "snapshot__crawl__schedule_id")
    change_form_template = "admin/core/archiveresult/change_form.html"
    list_select_related = ()
    list_display = (
        "details_link",
        "zip_link",
        "created_at",
        "snapshot_info",
        "tags_inline",
        "status_badge",
        "plugin_with_icon",
        "process_link",
        "machine_link",
        "cmd_str",
        "output_str_display",
    )
    list_display_links = None
    sort_fields = ("id", "created_at", "plugin", "status")
    readonly_fields = (
        "cmd",
        "cmd_version",
        "pwd",
        "admin_actions",
        "snapshot_info",
        "tags_str",
        "created_at",
        "modified_at",
        "output_summary",
        "plugin_with_icon",
        "process_link",
    )
    search_fields = (
        "snapshot__id",
        "snapshot__url",
        "snapshot__tags__name",
        "snapshot__crawl_id",
        "plugin",
        "hook_name",
        "output_str",
        "output_json",
        "process__cmd",
    )
    autocomplete_fields = ("snapshot",)

    fieldsets = (
        (
            "Snapshot",
            {
                "fields": ("snapshot", "snapshot_info", "tags_str"),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Plugin",
            {
                "fields": ("plugin_with_icon", "process_link", "status"),
                "classes": ("card",),
            },
        ),
        (
            "Timing",
            {
                "fields": ("start_ts", "end_ts", "created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
        (
            "Command",
            {
                "fields": ("cmd", "cmd_version", "pwd"),
                "classes": ("card",),
            },
        ),
        (
            "Output",
            {
                "fields": ("output_str", "output_json", "output_files", "output_size", "output_mimetypes"),
                "classes": ("card", "wide"),
            },
        ),
    )

    list_filter = ("status", "plugin", "start_ts")
    ordering = ("-start_ts",)
    list_per_page = 50

    paginator = AcceleratedPaginator
    save_on_top = True
    show_full_result_count = False

    actions = ("delete_selected",)

    class Meta:
        verbose_name = "Archive Result"
        verbose_name_plural = "Archive Results"

    def get_urls(self):
        return [
            path(
                "<hexuuid:object_id>/replay-command/",
                self.admin_site.admin_view(self.replay_command),
                name="core_archiveresult_replay_command",
            ),
            *super().get_urls(),
        ]

    def get_list_display(self, request):
        fields = super().get_list_display(request)
        return (
            fields
            if is_superuser(request)
            else tuple(field for field in fields if field not in {"process_link", "machine_link", "cmd_str"})
        )

    def get_fieldsets(self, request, obj=None):
        sections = super().get_fieldsets(request, obj)
        if is_superuser(request):
            return sections
        visible = []
        for title, options in sections:
            if title == "Command":
                continue
            fields = options.copy()
            fields["fields"] = tuple(field for field in options["fields"] if field != "process_link")
            visible.append((title, fields))
        return tuple(visible)

    def replay_command(self, request, object_id):
        # Replaying includes the machine's recorded environment. A grant
        # to the result itself covers its output, not host configuration.
        require_superuser(request)
        # Only Copy needs the recorded environment. Loading it while rendering
        # each row would undo defer() with one additional query per result.
        result = get_object_or_404(
            # Older results can have no recorded pwd. Its fallback uses the
            # snapshot path and crawl owner, without loading crawl URLs or config.
            ArchiveResult.objects.select_related("process", "snapshot__crawl__created_by").only(
                "plugin",
                "snapshot__crawl__created_by__username",
                "snapshot__fs_version",
                "snapshot__timestamp",
                "snapshot__bookmarked_at",
                "snapshot__created_at",
                "snapshot__url",
                "process__env",
                "process__config_set_id",
                "process__pwd",
                "process__url",
            ),
            pk=object_id,
        )
        if not self.has_view_or_change_permission(request, result):
            raise PermissionDenied
        return JsonResponse({"command": build_abx_dl_replay_command(result, config=request.archivebox_config)})

    def get_changelist(self, request, **kwargs):
        return ArchiveResultChangeList

    def change_view(self, request, object_id, form_url="", extra_context=None):
        self = copy(self)
        self.request = request
        return super().change_view(request, object_id, form_url, extra_context)

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if change and obj is not None:
            # One request-local normalization for the detail, its toolbar and
            # fieldsets. Do not refresh a manifest or inspect archived storage.
            manifest = obj.output_file_map()
            obj._render_output_file_map = manifest
            context["result_detail"] = self.result_detail(request, obj, manifest)
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)

    def result_detail(self, request, result, manifest):
        snapshot = result.snapshot
        crawl = snapshot.crawl
        if not request.user.is_superuser and not self.admin_site.get_model_admin(Crawl).has_view_or_change_permission(request, crawl):
            crawl = None
        process = result.process_record if request.user.is_superuser else None
        primary = result.embed_path() or ""
        primary_meta = manifest.get(primary) or manifest.get(primary.removeprefix(f"{result.plugin}/")) or {}
        sample = tuple(islice(manifest.values(), 12))

        def recorded_size(metadata):
            size = metadata.get("size")
            return size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None

        total_size = result.output_size if result.output_size > 0 else None
        if total_size is None and manifest and len(sample) == len(manifest):
            sizes = [recorded_size(metadata) for metadata in sample]
            if all(size is not None for size in sizes):
                total_size = sum(size for size in sizes if size is not None)
        primary_size = recorded_size(primary_meta)
        mimes = dict.fromkeys(mime.strip() for mime in result.output_mimetypes.split(",") if mime.strip())
        if not mimes:
            mimes = dict.fromkeys(mime for metadata in sample if isinstance(mime := metadata.get("mimetype"), str) and mime)

        # Limit the display copy by bytes, without encoding the whole DB value.
        output = result.output_str or ""
        limit = 20 * 1024
        output_prefix = output[:limit].encode("utf-8")
        output_preview = output_prefix[:limit].decode("utf-8", errors="ignore")
        # Match the Process page. Legacy rows already store a command line,
        # so only quote individual arguments when we have an argv list.
        cmd = process.cmd if process else None
        plugin_name = get_plugin_name(result.plugin)
        plugin = get_plugin_catalog().get(plugin_name)
        return {
            "description": plugin.manifest.get("description", "") if plugin else "",
            "docs_url": get_plugin_documentation(plugin_name)["docs_url"],
            "crawl": crawl,
            "snapshot": snapshot,
            "snapshot_url": self.get_snapshot_view_url(result, request=request),
            "status_badge": self.status_badge(result),
            "process": process,
            "command": shlex.join(str(arg) for arg in cmd) if isinstance(cmd, list) else str(cmd or ""),
            "output_preview": output_preview,
            "output_truncated": len(output) > limit or len(output_prefix) > limit,
            "primary": primary,
            "primary_size": printable_filesize(primary_size) if primary_size is not None else "",
            "file_count": len(manifest),
            "total_size": printable_filesize(total_size) if total_size is not None else "",
            "mimes": tuple(islice(mimes, 2)),
            "more_mimes": max(len(mimes) - 2, 0),
            "files_url": self.get_output_files_url(result, request=request),
            "output_url": self.get_output_view_url(result, request=request),
            "isolated_frames": request.archivebox_config.USES_SUBDOMAIN_ROUTING,
            # Anonymous single-host frames cannot complete a private replay
            # handoff. Leave the authenticated top-level links available.
            "public_replay": get_snapshot_permissions(snapshot) != PERMISSIONS_PRIVATE,
        }

    def get_admin_toolbar_actions(self, request, obj):
        if obj is None:
            return []
        self.request = request
        return [
            {
                "label": "Output",
                "svg_icon": "view",
                "url": self.get_output_view_url(obj, request=request),
                "title": "Open the archived output for this result",
            },
            {
                "label": "Files",
                "svg_icon": "folder",
                "url": self.get_output_files_url(obj, request=request),
                "title": "Browse the output files for this result",
            },
            {
                "label": "ZIP",
                "svg_icon": "download",
                "url": self.get_output_zip_url(obj, request=request),
                "kind": "accent",
                "css_classes": "archivebox-zip-button",
                "onclick": "return window.archiveboxHandleZipClick(this, event);",
                "extra_attrs": [("data-loading-label", "Preparing...")],
                "title": "Download all output files as a zip",
            },
            {
                "label": "Snapshot",
                "svg_icon": "external",
                "url": self.get_snapshot_view_url(obj, request=request),
                "title": "Open the parent snapshot view",
            },
        ]

    def changelist_view(self, request, extra_context=None):
        # Admin instances are shared. Keep link rendering and page size
        # bound to the same request as the scoped queryset.
        self = copy(self)
        self.request = request
        selected = request.GET.getlist(ACTION_CHECKBOX_NAME)
        if request.method == "GET" and request.GET.get("action") == "delete_selected" and selected:
            if not request.user.is_superuser:
                raise PermissionDenied
            if len(selected) > 100:
                raise SuspiciousOperation("Too many ArchiveResults selected for deletion")
            try:
                queryset = self.get_queryset(request).filter(pk__in=selected)
                if not queryset.exists():
                    snapshot = Snapshot.objects.filter(pk=request.GET.get("snapshot")).first()
                    return redirect(build_snapshot_detail_url(snapshot, request=request) if snapshot else request.path)
            except (ValidationError, ValueError):
                return redirect(request.path)
            return delete_selected(self, request, queryset) or redirect(request.path)
        handoff_snapshot = (
            request.GET.get("snapshot") if request.method == "POST" and request.GET.get("action") == "delete_selected" else None
        )
        if handoff_snapshot:
            request.GET = request.GET.copy()
            request.GET.clear()
            request.META["QUERY_STRING"] = ""
            try:
                handoff_snapshot = scoped_records(request.user, Snapshot.objects.filter(pk=handoff_snapshot)).first()
            except (ValidationError, ValueError):
                handoff_snapshot = None
        saved_list_per_page = self.list_per_page
        setattr(self, "list_per_page", request.archivebox_config.SNAPSHOTS_PER_PAGE)
        try:
            response = super().changelist_view(request, extra_context)
            if (
                handoff_snapshot
                and response.status_code in (301, 302)
                and not self.get_queryset(request)
                .filter(
                    pk__in=request.POST.getlist(ACTION_CHECKBOX_NAME),
                )
                .exists()
            ):
                return redirect(build_snapshot_detail_url(handoff_snapshot, request=request))
            return response
        finally:
            setattr(self, "list_per_page", saved_list_per_page)

    def get_queryset(self, request):
        ordering = request.GET.get("o")
        ordering_fields = set()
        if ordering:
            for part in ordering.split("."):
                if not part:
                    continue
                try:
                    idx = abs(int(part)) - 1
                except ValueError:
                    continue
                if 0 <= idx < len(self.list_display):
                    ordering_fields.add(self.list_display[idx])

        is_change = request.resolver_match.url_name == "core_archiveresult_change"
        is_changelist = request.resolver_match.url_name == "core_archiveresult_changelist"
        process_prefetch = "process__machine"
        snapshot_queryset = Snapshot.objects.defer("config", "notes").prefetch_related("crawl__created_by", "tags")
        if is_change or is_changelist:
            snapshot_queryset = Snapshot.objects.defer("config", "notes").prefetch_related(
                Prefetch("crawl", queryset=Crawl.objects.select_related("created_by").defer("urls", "config", "notes")),
                "tags",
            )
        if is_change:
            process_prefetch = Prefetch(
                "process",
                queryset=Process.objects.select_related("binary").defer("env", "stdout", "stderr"),
            )
        elif is_changelist:
            process_prefetch = Prefetch(
                "process",
                queryset=Process.objects.select_related("machine").defer("env", "stdout", "stderr", "machine__stats", "machine__config"),
            )
        qs = super().get_queryset(request).prefetch_related(Prefetch("snapshot", queryset=snapshot_queryset), process_prefetch)
        if ordering_fields:
            # Django applies the selected columns and a deterministic PK tie
            # break. Appending the default start_ts after that unique PK makes
            # SQLite discard the created_at index and sort the whole table.
            qs = qs.order_by()
        if is_change:
            qs = qs.defer("notes")
        else:
            qs = qs.defer("notes", "output_json")
        if "tags_inline" in ordering_fields:
            qs = qs.annotate(snapshot_first_tag=Min("snapshot__tags__name"))
        return qs

    def get_search_results(self, request, queryset, search_term):
        if not search_term:
            return queryset, False

        queryset = queryset.annotate(
            snapshot_id_text=Cast("snapshot__id", output_field=TextField()),
            snapshot_crawl_id_text=Cast("snapshot__crawl_id", output_field=TextField()),
            output_json_text=Cast("output_json", output_field=TextField()),
            cmd_text=Cast("process__cmd", output_field=TextField()),
        )

        search_bits = [
            bit[1:-1] if len(bit) >= 2 and bit[0] == bit[-1] and bit[0] in {'"', "'"} else bit for bit in smart_split(search_term)
        ]
        search_bits = [bit.strip() for bit in search_bits if bit.strip()]
        if not search_bits:
            return queryset, False

        filters = []
        for bit in search_bits:
            filters.append(
                Q(snapshot_id_text__icontains=bit)
                | Q(snapshot__url__icontains=bit)
                | Q(snapshot__tags__name__icontains=bit)
                | Q(snapshot_crawl_id_text__icontains=bit)
                | Q(plugin__icontains=bit)
                | Q(hook_name__icontains=bit)
                | Q(output_str__icontains=bit)
                | Q(output_json_text__icontains=bit)
                | (Q(cmd_text__icontains=bit) if is_superuser(request) else Q()),
            )

        return queryset.filter(reduce(and_, filters)).distinct(), True

    def get_snapshot_view_url(self, result: ArchiveResult, request=None) -> str:
        request = request if request is not None else self.request
        return build_snapshot_detail_url(
            result.snapshot,
            request=request,
            config=request.archivebox_config,
        )

    def get_output_view_url(self, result: ArchiveResult, request=None) -> str:
        request = request if request is not None else self.request
        config = request.archivebox_config
        output_path = get_snapshot_output_anchor(result.plugin, result.embed_path() or "")
        return build_snapshot_detail_url(
            result.snapshot,
            output_path=output_path,
            request=request,
            config=config,
        )

    def get_output_files_url(self, result: ArchiveResult, request=None) -> str:
        request = request if request is not None else self.request
        return build_snapshot_files_url(
            str(result.snapshot_id),
            result.output_folder_path(),
            request=request,
            config=request.archivebox_config,
        )

    def get_output_zip_url(self, result: ArchiveResult, request=None) -> str:
        request = request if request is not None else self.request
        return build_snapshot_zip_url(
            str(result.snapshot_id),
            result.output_folder_path(),
            request=request,
            config=request.archivebox_config,
        )

    @admin.display(description="Details", ordering="id")
    def details_link(self, result):
        return format_html(
            '<a href="{}"><code>{}</code></a>',
            reverse("admin:core_archiveresult_change", args=[result.id]),
            str(result.id)[-8:],
        )

    @admin.display(description="Zip")
    def zip_link(self, result):
        return format_html(
            '<a href="{}" class="archivebox-zip-button" data-loading-mode="spinner-only" onclick="return window.archiveboxHandleZipClick(this, event);" style="display:inline-flex; align-items:center; justify-content:center; gap:4px; width:48px; min-width:48px; height:24px; padding:0; box-sizing:border-box; border-radius:999px; border:1px solid light-dark(#bfdbfe, var(--line)); background:light-dark(#eff6ff, var(--selected)); color:light-dark(#1d4ed8, var(--blue)); font-size:11px; font-weight:600; line-height:1; text-decoration:none;"><span class="archivebox-zip-spinner" aria-hidden="true"></span><span class="archivebox-zip-label">⬇ ZIP</span></a>',
            self.get_output_zip_url(result),
        )

    @admin.display(description="")
    def admin_actions(self, result):
        return format_html(
            """
            <div style="display: flex; flex-wrap: wrap; gap: 12px; align-items: center;">
                <a class="btn" style="display: inline-flex; align-items: center; gap: 6px; padding: 10px 16px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 8px; color: light-dark(#334155, var(--ink)); text-decoration: none; font-size: 14px; font-weight: 500;"
                   href="{}">
                    📄 View Output
                </a>
                <a class="btn" style="display: inline-flex; align-items: center; gap: 6px; padding: 10px 16px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 8px; color: light-dark(#334155, var(--ink)); text-decoration: none; font-size: 14px; font-weight: 500;"
                   href="{}">
                    📁 Output files
                </a>
                <a class="btn archivebox-zip-button" style="display: inline-flex; align-items: center; gap: 6px; padding: 10px 16px; background: light-dark(#eff6ff, var(--selected)); border: 1px solid light-dark(#bfdbfe, var(--line)); border-radius: 8px; color: light-dark(#1d4ed8, var(--blue)); text-decoration: none; font-size: 14px; font-weight: 500;"
                   href="{}"
                   data-loading-label="Preparing..."
                   onclick="return window.archiveboxHandleZipClick(this, event);">
                    <span class="archivebox-zip-spinner" aria-hidden="true"></span>
                    <span class="archivebox-zip-label">⬇ Download Zip</span>
                </a>
                <a class="btn" style="display: inline-flex; align-items: center; gap: 6px; padding: 10px 16px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 8px; color: light-dark(#334155, var(--ink)); text-decoration: none; font-size: 14px; font-weight: 500;"
                   href="{}">
                    🗂 Snapshot
                </a>
            </div>
            """,
            self.get_output_view_url(result),
            self.get_output_files_url(result),
            self.get_output_zip_url(result),
            self.get_snapshot_view_url(result),
        )

    @admin.display(
        description="Snapshot",
        ordering="snapshot__url",
    )
    def snapshot_info(self, result):
        snapshot_id = str(result.snapshot_id)
        request = self.request
        return format_html(
            '<a href="{}"><b><code>[{}]</code></b> &nbsp; {} &nbsp; {}</a><br/>',
            build_snapshot_detail_url(
                result.snapshot,
                request=request,
                config=request.archivebox_config,
            ),
            snapshot_id[:8],
            result.snapshot.bookmarked_at.strftime("%Y-%m-%d %H:%M"),
            result.snapshot.url[:128],
        )

    @admin.display(
        description="Snapshot Tags",
    )
    def tags_str(self, result):
        return result.snapshot.tags_str()

    @admin.display(description="Tags", ordering="snapshot_first_tag")
    def tags_inline(self, result):
        widget = InlineTagEditorWidget(snapshot_id=str(result.snapshot_id), editable=False)
        tags_html = widget.render(
            name=f"tags_{result.snapshot_id}",
            value=result.snapshot.tags.all(),
            attrs={"id": f"tags_{result.snapshot_id}"},
            snapshot_id=str(result.snapshot_id),
        )
        return mark_safe(f'<span class="tags-inline-editor">{tags_html}</span>')

    @admin.display(description="Status", ordering="status")
    def status_badge(self, result):
        status = result.status or ArchiveResult.StatusChoices.QUEUED
        return format_html(
            '<span class="status-badge {} status-{}">{}</span>',
            status,
            status,
            result.get_status_display() or status,
        )

    @admin.display(description="Plugin", ordering="plugin")
    def plugin_with_icon(self, result):
        icon = get_plugin_icon(result.plugin)
        # Resolves every plugin dir on disk; look it up once per row.
        plugin_admin_url = get_plugin_admin_url(result.plugin)
        return format_html(
            '<a class="archive-result-plugin-link" href="{}" title="{}">{}<code>{}</code></a>',
            plugin_admin_url,
            result.plugin,
            icon,
            result.plugin,
        )

    @admin.display(description="Process", ordering="process__pid")
    def process_link(self, result):
        process = result.process_record
        if not process:
            return "-"
        process_label = get_process_link_label(process)
        return format_html(
            '<a href="{}"><code>{}</code></a>',
            reverse("admin:machine_process_change", args=[process.id]),
            process_label,
        )

    @admin.display(description="Machine", ordering="process__machine__hostname")
    def machine_link(self, result):
        process = result.process_record
        if not process or not process.machine_id:
            return "-"
        machine = process.machine
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:machine_machine_change", args=[machine.id]),
            machine.hostname,
        )

    @admin.display(description="Command")
    def cmd_str(self, result):
        display_cmd = build_abx_dl_display_command(result)
        return format_html(
            """
            <div style="position: relative; width: 100%; max-width: 100%; overflow: hidden; box-sizing: border-box;">
                <button type="button"
                        data-command-url="{}"
                        style="position: absolute; top: 50%; transform: translateY(-50%); right: 6px; margin: 0; z-index: 1; padding: 2px 8px; border: 0; border-radius: 4px; background: light-dark(#e2e8f0, var(--hint)); color: light-dark(#334155, var(--ink)); font-size: 11px; cursor: pointer;">
                    Copy
                </button>
                <code title="{}" style="display: block; width: 100%; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; padding: 8px 56px 8px 8px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 6px; font-size: 11px; box-sizing: border-box;">
                    {}
                </code>
            </div>
            """,
            reverse("admin:core_archiveresult_replay_command", args=[result.pk]),
            display_cmd,
            display_cmd,
        )

    def output_display(self, result):
        request = self.request
        config = request.archivebox_config
        # Determine output link path - use embed_path() which checks output_files
        embed_path = result.embed_path()
        output_url = (
            build_snapshot_url(str(result.snapshot_id), embed_path, request=request, config=config)
            if result.status == "succeeded" and embed_path
            else build_snapshot_detail_url(result.snapshot, request=request, config=config)
        )
        return format_html(
            '<a href="{}" class="output-link">↗️</a><pre>{}</pre>',
            output_url,
            result.output_str_for_display(),
        )

    @admin.display(description="Output", ordering="output_str")
    def output_str_display(self, result):
        output_text = str(result.output_str_for_display() or "").strip()
        if not output_text:
            return "-"

        request = self.request
        live_path = result.embed_path()
        if live_path:
            return format_html(
                '<a href="{}" title="{}"><code>{}</code></a>',
                build_snapshot_url(str(result.snapshot_id), live_path, request=request, config=request.archivebox_config),
                output_text,
                output_text,
            )

        return format_html(
            '<span title="{}">{}</span>',
            output_text,
            output_text,
        )

    def output_summary(self, result):
        output_html = format_html('<pre style="display: inline-block">{}</pre>', result.output_str_for_display())
        file_map = result.output_file_map()
        paths = sorted({path for key in file_map if (path := result.output_file_path(key, output_file_map=file_map))})
        if paths:
            output_html += format_html(
                '<br/><a href="{}">See result files ...</a><pre><code>{}</code></pre>',
                self.get_output_files_url(result),
                "\n".join(paths),
            )
        return output_html


def register_admin(admin_site):
    admin_site.register(ArchiveResult, ArchiveResultAdmin)
