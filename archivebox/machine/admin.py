__package__ = "archivebox.machine"

from typing import cast
from django.contrib.auth.models import User
from django.forms import ModelChoiceField
from archivebox.core.models import ArchiveResult
import json
import shlex
from pathlib import Path

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.options import IncorrectLookupParameters
from django.contrib.admin.views.main import ChangeList
from django.db import DatabaseError, transaction
from django.db.models import DurationField, ExpressionWrapper, F, Prefetch
from django.db.models.functions import Coalesce, Now
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import SimpleLazyObject
from django.utils.html import format_html
from django_object_actions import action

from archivebox.core.admin_permissions import SuperuserAdminMixin
from django_admin_change_form.admin import related_preview
from archivebox.base_models.admin import BaseModelAdmin, ConfigEditorMixin
from archivebox.machine.env_util import env_to_dotenv_text
from archivebox.machine.forms import MachineAdminForm
from archivebox.machine.models import Binary, Machine, NetworkInterface, Process
from archivebox.misc.logging_util import printable_filesize
from django_queryset_pagination.paginators import AcceleratedPaginator


def _render_copy_block(text: str, *, multiline: bool = False):
    if multiline:
        return format_html(
            """
            <div style="position: relative; width: 100%; max-width: 100%; overflow: hidden; box-sizing: border-box;">
                <button type="button"
                        data-command="{}"
                        onclick="(function(btn){{var text=btn.dataset.command||''; if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(text);}} else {{var ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);}}}})(this); return false;"
                        style="position: absolute; top: 6px; right: 6px; z-index: 1; padding: 2px 8px; border: 0; border-radius: 4px; background: light-dark(#e2e8f0, var(--hint)); color: light-dark(#334155, var(--ink)); font-size: 11px; cursor: pointer;">
                    Copy
                </button>
                <pre title="{}" style="display: block; width: 100%; max-width: 100%; overflow: auto; max-height: 300px; margin: 0; padding: 8px 56px 8px 8px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 6px; font-size: 11px; line-height: 1.45; white-space: pre-wrap; word-break: break-word; box-sizing: border-box;">{}</pre>
            </div>
            """,
            text,
            text,
            text,
        )
    return format_html(
        """
        <div style="position: relative; width: 100%; max-width: 100%; overflow: hidden; box-sizing: border-box;">
            <button type="button"
                    data-command="{}"
                    onclick="(function(btn){{var text=btn.dataset.command||''; if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(text);}} else {{var ta=document.createElement('textarea'); ta.value=text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);}}}})(this); return false;"
                    style="position: absolute; top: 6px; right: 6px; z-index: 1; padding: 2px 8px; border: 0; border-radius: 4px; background: light-dark(#e2e8f0, var(--hint)); color: light-dark(#334155, var(--ink)); font-size: 11px; cursor: pointer;">
                Copy
            </button>
            <code title="{}" style="display: block; width: 100%; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; padding: 8px 56px 8px 8px; background: light-dark(#f8fafc, var(--base)); border: 1px solid light-dark(#e2e8f0, var(--line)); border-radius: 6px; font-size: 11px; box-sizing: border-box;">
                {}
            </code>
        </div>
        """,
        text,
        text,
        text,
    )


def _format_process_duration_seconds(started_at, ended_at) -> str:
    if not started_at:
        return "-"

    end_time = ended_at or timezone.now()
    seconds = max((end_time - started_at).total_seconds(), 0.0)
    if seconds < 1:
        return f"{seconds:.2f}s"
    if seconds < 10 and seconds != int(seconds):
        return f"{seconds:.1f}s"
    return f"{int(seconds)}s"


class MachineModelAdmin(SuperuserAdminMixin, BaseModelAdmin):
    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        # Preserve Django's date/time parsing and calendar controls while
        # giving empty timestamps the same visual treatment as other values.
        if retry := form.base_fields.get("retry_at"):
            for widget in retry.widget.widgets:
                widget.attrs["placeholder"] = "—"
        return form

    def machine_diagram(self, request, obj, *, provider=False):
        """Follow recorded relations only. A process can have no known binary."""
        machine = obj if isinstance(obj, Machine) else obj.machine
        binary = obj if isinstance(obj, Binary) else None
        process = obj if isinstance(obj, Process) else None
        current = "provider" if provider else obj._meta.model_name
        show_machine = self.admin_site.get_model_admin(Machine).has_view_or_change_permission(request, machine)
        show_binaries = self.admin_site.get_model_admin(Binary).has_view_or_change_permission(request)
        show_processes = self.admin_site.get_model_admin(Process).has_view_or_change_permission(request)
        if process and show_binaries:
            binary = process.binary
        processes = Process.objects.only("parent_id", "pid", "status", "process_type").order_by("-created_at")
        provider_name = binary.binprovider if binary else ""
        scope = {"machine_id": machine.pk}
        diagram = {
            "current": current,
            "machine": machine if show_machine else None,
            "provider": provider_name,
            "binary": None if provider else binary,
            "process": process,
        }
        if current == "machine" and show_binaries:
            providers = Binary.objects.exclude(binprovider="").values_list("binprovider", flat=True).distinct().order_by("binprovider")
            diagram["providers"] = related_preview(providers, scope)
        if provider_name:
            diagram["provider_url"] = reverse("admin:machine_binary_changelist", query={**scope, "binprovider": provider_name})
        if current in ("machine", "provider") and show_binaries:
            binaries = Binary.objects.only("name", "version", "status").order_by("-created_at")
            diagram["binaries"] = related_preview(binaries, {**scope, "binprovider": provider_name} if provider else scope)
        if current != "process" and show_processes:
            if provider:
                scope = {**scope, "binary__binprovider": provider_name}
            elif binary:
                scope = {"binary_id": binary.pk}
            diagram["processes"] = related_preview(processes, scope)
        if current == "process":
            # Limit both depth and breadth. Each linked child opens its own
            # subtree, so even long-lived supervisors have bounded previews.
            children = list(processes.filter(parent_id=obj.pk)[:13])
            branches = {child.pk: [] for child in children[:12]}
            if branches:
                for descendant in processes.filter(parent_id__in=branches.keys())[:24]:
                    branches[descendant.parent_id].append(descendant)
            diagram["subprocesses"] = [(child, branches[child.pk]) for child in children[:12]]
            diagram["more"] = len(children) > 12
        return diagram

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        if obj and not context.get("is_popup"):
            # Django constructs the response inside the edit transaction.
            # Resolve the diagram once at template render time, after SQLite
            # releases the writer, including on form validation failures.
            context["machine_diagram"] = SimpleLazyObject(lambda: self.machine_diagram(request, obj))
        return super().render_change_form(request, context, add=add, change=change, form_url=form_url, obj=obj)


class MachineAdmin(ConfigEditorMixin, MachineModelAdmin):
    # Editing host configuration or browser state requires machine administrator access.
    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method == "GET" and not getattr(request, "migration_warning", "") and self.has_change_permission(request):
            from archivebox.config.collection import sync_machine_and_file

            # A load-balanced request may edit a peer. Only reconcile the
            # local row with this server's file, before loading the form.
            local = Machine.current_readonly()
            if local is not None and str(local.pk) == object_id:
                sync_machine_and_file(local, startup=False)
                request._archivebox_config_machine = local
                request.__dict__.pop("archivebox_config", None)
        return super().change_view(request, object_id, form_url, extra_context)

    config_includes_machine_settings = True
    reserve_sqlite_config_writer = True
    form = MachineAdminForm
    change_form_template = "admin/machine/machine/change_form.html"
    list_display = (
        "id_display",
        "created_at",
        "hostname",
        "ips",
        "os_platform",
        "hw_in_docker",
        "hw_in_vm",
        "hw_manufacturer",
        "hw_product",
        "os_arch",
        "os_family",
        "os_release",
        "hw_uuid",
        "health_display",
    )
    sort_fields = (
        "id",
        "created_at",
        "hostname",
        "ips",
        "os_platform",
        "hw_in_docker",
        "hw_in_vm",
        "hw_manufacturer",
        "hw_product",
        "os_arch",
        "os_family",
        "os_release",
        "hw_uuid",
    )
    search_fields = (
        "id",
        "guid",
        "hostname",
        "networkinterface__ip_public",
        "networkinterface__ip_local",
        "hw_manufacturer",
        "hw_product",
        "hw_uuid",
        "os_platform",
        "os_family",
        "os_arch",
        "os_release",
        "os_kernel",
    )

    def response_change(self, request, obj):
        local = getattr(request, "_archivebox_config_machine", None)
        if local and obj == local and not (local.config or {}).get("ALLAUTH_ENABLED") and (obj.config or {}).get("ALLAUTH_ENABLED") is True:
            from threading import Thread
            from archivebox.workers.supervisord_util import enable_allauth

            # The new workers need the committed config. Let the save redirect finish during setup.
            transaction.on_commit(Thread(target=enable_allauth).start, robust=True)

        # The wizard stages access settings in the Machine form. Only leave
        # the review screen after Django validates and saves those changes.
        if "_storage" in request.POST and cast(User, request.user).is_superuser:
            return redirect("storage:index")
        return super().response_change(request, obj)

    readonly_fields = ("guid", "created_at", "modified_at", "ips")

    fieldsets = (
        (
            "Identity",
            {
                "fields": ("hostname", "guid", "ips"),
                "classes": ("card",),
            },
        ),
        (
            "Hardware",
            {
                "fields": ("hw_manufacturer", "hw_product", "hw_uuid", "hw_in_docker", "hw_in_vm"),
                "classes": ("card",),
            },
        ),
        (
            "Operating System",
            {
                "fields": ("os_platform", "os_family", "os_arch", "os_kernel", "os_release"),
                "classes": ("card",),
            },
        ),
        (
            "Statistics",
            {
                "fields": ("stats", "num_uses_succeeded", "num_uses_failed"),
                "classes": ("card",),
            },
        ),
        (
            "Additional configuration",
            {
                "fields": ("config",),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
    )

    list_filter = ("hw_in_docker", "hw_in_vm", "os_arch", "os_family", "os_platform")
    ordering = ("-created_at",)
    list_per_page = 100
    actions = ("delete_selected",)

    @admin.display(description="Public IP", ordering="networkinterface__ip_public")
    def ips(self, machine):
        return format_html(
            '<a href="/admin/machine/networkinterface/?q={}"><b><code>{}</code></b></a>',
            machine.id,
            ", ".join(machine.networkinterface_set.values_list("ip_public", flat=True)),
        )

    @admin.display(description="Health", ordering="health")
    def health_display(self, obj):
        h = obj.health
        color = "light-dark(green, #81d7aa)" if h >= 80 else "orange" if h >= 50 else "light-dark(red, #ff9996)"
        return format_html('<span style="color: {};">{}</span>', color, h)

    @admin.display(description="ID", ordering="id")
    def id_display(self, machine):
        # Highlight the row representing the machine that ``Machine.current()``
        # resolves to in this process — that's the one whose ``config`` is
        # actually being applied at runtime. Important to surface here because
        # a collection can accumulate stale Machine rows from prior hosts (VM
        # snapshots, container rebuilds, hostname changes), and editing the
        # wrong one silently produces "I set BASE_URL but it didn't stick."
        from archivebox.machine.models import Machine

        try:
            current_id = str(Machine.current().pk)
        except (DatabaseError, RuntimeError, TypeError, ValueError):
            current_id = None

        machine_id = str(machine.pk)
        short_id = machine_id[:8]
        if current_id and machine_id == current_id:
            return format_html(
                '<span style="display:inline-block;background:#16a34a;color:#fff;'
                "padding:1px 6px;border-radius:3px;font-weight:800;font-size:11px;"
                'margin-right:6px;letter-spacing:0.3px;">★ CURRENT</span>'
                '<code style="font-weight:700;">{}</code>',
                short_id,
            )
        return format_html(
            '<code style="color:light-dark(#888, var(--muted));">{}</code>',
            short_id,
        )


class NetworkInterfaceAdmin(SuperuserAdminMixin, BaseModelAdmin):
    list_display = (
        "id",
        "created_at",
        "machine_info",
        "ip_public",
        "dns_server",
        "isp",
        "country",
        "region",
        "city",
        "iface",
        "ip_local",
        "mac_address",
        "health_display",
    )
    sort_fields = (
        "id",
        "created_at",
        "machine_info",
        "ip_public",
        "dns_server",
        "isp",
        "country",
        "region",
        "city",
        "iface",
        "ip_local",
        "mac_address",
    )
    search_fields = (
        "id",
        "machine__id",
        "iface",
        "ip_public",
        "ip_local",
        "mac_address",
        "dns_server",
        "hostname",
        "isp",
        "city",
        "region",
        "country",
    )

    readonly_fields = ("machine", "created_at", "modified_at", "mac_address", "ip_public", "ip_local", "dns_server")

    fieldsets = (
        (
            "Machine",
            {
                "fields": ("machine",),
                "classes": ("card",),
            },
        ),
        (
            "Network",
            {
                "fields": ("iface", "ip_public", "ip_local", "mac_address", "dns_server"),
                "classes": ("card",),
            },
        ),
        (
            "Location",
            {
                "fields": ("hostname", "isp", "city", "region", "country"),
                "classes": ("card",),
            },
        ),
        (
            "Usage",
            {
                "fields": ("num_uses_succeeded", "num_uses_failed"),
                "classes": ("card",),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
    )

    list_filter = ("isp", "country", "region")
    ordering = ("-created_at",)
    list_per_page = 100
    actions = ("delete_selected",)

    @admin.display(description="Machine", ordering="machine__id")
    def machine_info(self, iface):
        return format_html(
            '<a href="/admin/machine/machine/{}/change"><b><code>[{}]</code></b> &nbsp; {}</a>',
            iface.machine.id,
            str(iface.machine.id)[:8],
            iface.machine.hostname,
        )

    @admin.display(description="Health", ordering="health")
    def health_display(self, obj):
        h = obj.health
        color = "light-dark(green, #81d7aa)" if h >= 80 else "orange" if h >= 50 else "light-dark(red, #ff9996)"
        return format_html('<span style="color: {};">{}</span>', color, h)


class BinaryAdmin(MachineModelAdmin):
    change_list_template = "admin/machine/binary/change_list.html"
    list_display = ("id", "created_at", "machine_info", "name", "binprovider", "version", "abspath", "sha256", "status", "health_display")
    sort_fields = ("id", "created_at", "machine_info", "name", "binprovider", "version", "abspath", "sha256", "status")
    search_fields = ("id", "machine__id", "name", "binprovider", "version", "abspath", "sha256")

    readonly_fields = ("created_at", "modified_at", "output_dir")

    fieldsets = (
        ("Binary Info", {"fields": ("name", "version", "binprovider", "binproviders", "sha256")}),
        ("State", {"fields": ("status", "retry_at", "created_at", "modified_at")}),
        ("Location", {"fields": ("machine", "abspath", "output_dir")}),
        ("Usage", {"fields": ("num_uses_succeeded", "num_uses_failed")}),
        ("Overrides", {"fields": ("overrides",), "classes": ("wide", "collapse")}),
    )

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        # Providers are names on binaries, not independent database rows.
        # Use the validated, paginated list as the provider's detail view.
        context = getattr(response, "context_data", None)
        if (
            context
            and context.get("cl")
            and request.GET.get("machine_id")
            and (request.GET.get("binprovider") or request.GET.get("binprovider__exact"))
        ):
            binary = next(iter(context["cl"].result_list), None)
            if binary:
                context["machine_diagram"] = self.machine_diagram(request, binary, provider=True)
        return response

    def get_form(self, request, obj=None, change=False, **kwargs):
        # Textareas let long paths and hashes wrap without truncating the
        # recorded value. ModelForm still validates both as CharFields.
        kwargs["widgets"] = {key: forms.Textarea(attrs={"rows": 1}) for key in ("abspath", "sha256")}
        kwargs["labels"] = {
            "binprovider": "Installed with",
            "binproviders": "Allowed providers",
            "abspath": "Absolute path",
            "sha256": "SHA-256",
            "num_uses_succeeded": "Succeeded",
            "num_uses_failed": "Failed",
        }
        form = super().get_form(request, obj, change=change, **kwargs)
        if "machine" in form.base_fields:
            # Different machines can have the same hostname.
            cast(ModelChoiceField, form.base_fields["machine"]).label_from_instance = lambda obj: f"{obj.hostname} [{str(obj.pk)[:8]}]"
        return form

    list_filter = ("name", "binprovider", "status", "machine_id")
    ordering = ("-created_at",)
    list_per_page = 100
    actions = ("delete_selected",)

    @admin.display(description="Machine", ordering="machine__id")
    def machine_info(self, binary):
        return format_html(
            '<a href="/admin/machine/machine/{}/change"><b><code>[{}]</code></b> &nbsp; {}</a>',
            binary.machine.id,
            str(binary.machine.id)[:8],
            binary.machine.hostname,
        )

    @admin.display(description="Health", ordering="health")
    def health_display(self, obj):
        h = obj.health
        color = "light-dark(green, #81d7aa)" if h >= 80 else "orange" if h >= 50 else "light-dark(red, #ff9996)"
        return format_html('<span style="color: {};">{}</span>', color, h)


class ProcessExitCodeFilter(admin.AllValuesFieldListFilter):
    """Keep exact exit-code URLs without enumerating the process history."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        common_codes = {0, 1, 2, 124, 125, 126, 127, 130, 137, 143}
        for value in self.lookup_val or ():
            try:
                common_codes.add(int(value))
            except (TypeError, ValueError):
                pass
        setattr(self, "lookup_choices", (*sorted(common_codes), None))


class ProcessChangeList(ChangeList):
    def get_filters_params(self, params=None):
        filters = super().get_filters_params(params)
        if "worker_type__in" not in filters and filters.get("worker_type") in (["rule"], ["webhook"]):
            # Keep rule history and existing Process links usable across upgrades.
            del filters["worker_type"]
            filters["worker_type__in"] = ["rule,webhook"]
        return filters

    def get_results(self, request):
        if request.method != "GET" or (request.GET.keys() - {"p"}):
            return super().get_results(request)

        # Match the Snapshot changelist's bounded first render: a lookahead
        # row supplies Next without counting every stored Process. Keep the
        # stock exact paginator for every explicit filter or action.
        if self.page_num < 1:
            raise IncorrectLookupParameters
        start = (self.page_num - 1) * self.list_per_page
        rows = list(self.queryset[start : start + self.list_per_page + 1])
        if start and not rows:
            raise IncorrectLookupParameters
        observed = start + len(rows)
        self.queryset.query._count_hint = observed
        super().get_results(request)

        has_next = len(rows) > self.list_per_page
        self.result_list = rows[: self.list_per_page]
        self.result_count_exact = not has_next
        self.display_result_count = observed
        self.next_page_url = self.get_query_string({"p": self.page_num + 1}) if has_next else None
        self.previous_page_url = self.get_query_string({"p": self.page_num - 1}) if self.page_num > 1 else None


class ProcessAdmin(MachineModelAdmin):
    diagram_lookups = ("binary__binprovider",)
    list_display = (
        "id",
        "created_at",
        "machine_info",
        "archiveresult_link",
        "snapshot_link",
        "crawl_link",
        "cmd_str",
        "status_badge",
        "duration_display",
        "exit_code",
        "pid",
        "output_summary",
        "binary_info",
    )
    sort_fields = (
        "id",
        "created_at",
        "machine_info",
        "archiveresult_link",
        "snapshot_link",
        "crawl_link",
        "cmd_str",
        "status_badge",
        "duration_display",
        "exit_code",
        "pid",
        "output_summary",
        "binary_info",
    )
    search_fields = ("id", "machine__id", "binary__name", "cmd", "pwd", "stdout", "stderr", "env")

    readonly_fields = (
        "created_at",
        "modified_at",
        "machine",
        "machine_info",
        "binary_link",
        "iface_link",
        "archiveresult_link",
        "snapshot_link",
        "crawl_link",
        "cmd_display",
        "env_display",
        "stdout_display",
        "stderr_display",
        "archiveresult_output_display",
        "timeout",
        "pid",
        "exit_code",
        "url",
        "started_at",
        "ended_at",
        "duration_display",
    )

    fieldsets = (
        (
            "Process Info",
            {
                "fields": ("machine_info", "archiveresult_link", "snapshot_link", "crawl_link", "status", "retry_at"),
                "classes": ("card",),
            },
        ),
        (
            "Execution",
            {
                "fields": ("binary_link", "iface_link", "pid", "exit_code", "url"),
                "classes": ("card",),
            },
        ),
        (
            "Command",
            {
                "fields": ("cmd_display", "pwd", "env_display", "timeout"),
                "classes": ("card", "wide"),
            },
        ),
        (
            "Timing",
            {
                "fields": ("started_at", "ended_at", "duration_display"),
                "classes": ("card",),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "modified_at"),
                "classes": ("card",),
            },
        ),
        (
            "Output",
            {
                "fields": ("stdout_display", "stderr_display", "archiveresult_output_display"),
                "classes": ("card", "wide", "collapse"),
            },
        ),
    )

    list_filter = ("status", ("exit_code", ProcessExitCodeFilter), "machine_id")
    show_full_result_count = False
    ordering = ("-created_at",)
    list_per_page = 100
    paginator = AcceleratedPaginator
    actions = ("kill_processes", "delete_selected")
    change_actions = ("kill_process",)

    def get_changelist(self, request, **kwargs):
        return ProcessChangeList

    def get_queryset(self, request):
        queryset = (
            super()
            .get_queryset(request)
            .select_related("binary", "iface", "archiveresult__snapshot__crawl")
            .annotate(
                runtime_sort=ExpressionWrapper(
                    Coalesce(F("ended_at"), Now()) - F("started_at"),
                    output_field=DurationField(),
                ),
            )
        )

        # List rows never render environments or log bodies. Keep search predicates intact,
        # and leave detail/action querysets fully loaded for their consumers.
        if (
            request.method == "GET"
            and request.resolver_match is not None
            and request.resolver_match.url_name == "machine_process_changelist"
        ):
            # The Machine INNER JOIN made SQLite walk per-machine Process
            # indexes and sort millions of rows just to display the newest 100.
            # Fetch their labels after pagination so the time index can drive it.
            return queryset.defer(
                "env",
                "stdout",
                "stderr",
                "archiveresult__snapshot__crawl__urls",
                "archiveresult__snapshot__crawl__config",
            ).prefetch_related(
                Prefetch("machine", queryset=Machine.objects.only("id", "hostname")),
            )
        return queryset.select_related("machine")

    def _terminate_processes(self, request, processes):
        terminated = 0
        skipped = 0

        for process in processes:
            if process.status == Process.StatusChoices.EXITED or not process.is_running:
                skipped += 1
                continue
            if process.terminate():
                terminated += 1
            else:
                skipped += 1

        if terminated:
            self.message_user(
                request,
                f"Killed {terminated} running process{'es' if terminated != 1 else ''}.",
                level=messages.SUCCESS,
            )
        if skipped:
            self.message_user(
                request,
                f"Skipped {skipped} process{'es' if skipped != 1 else ''} that were already exited.",
                level=messages.INFO,
            )

        return terminated, skipped

    @admin.action(description="Kill selected processes")
    def kill_processes(self, request, queryset):
        self._terminate_processes(request, queryset)

    @action(
        label="Kill",
        description="Kill this process if it is still running",
        attrs={"class": "deletelink"},
        methods=("POST",),
    )
    def kill_process(self, request, obj):
        self._terminate_processes(request, [obj])
        return redirect("admin:machine_process_change", obj.pk)

    @admin.display(description="Machine", ordering="machine__id")
    def machine_info(self, process):
        return format_html(
            '<a href="/admin/machine/machine/{}/change"><b><code>[{}]</code></b> &nbsp; {}</a>',
            process.machine.id,
            str(process.machine.id)[:8],
            process.machine.hostname,
        )

    @admin.display(description="Binary", ordering="binary__name")
    def binary_info(self, process):
        if not process.binary:
            return "-"
        # The process queryset already joins the result for hooks whose
        # original argv no longer contains the script path.
        hook = process.hook_script_name or process.hook_name
        return format_html(
            '<a href="/admin/machine/binary/{}/change"><code>{}</code> v{}</a>',
            process.binary.id,
            f"{process.binary.name} {hook}" if hook else process.binary.name,
            process.binary.version,
        )

    @admin.display(description="Binary", ordering="binary__name")
    def binary_link(self, process):
        return self.binary_info(process)

    @admin.display(description="Network Interface", ordering="iface__id")
    def iface_link(self, process):
        if not process.iface:
            return "-"
        return format_html(
            '<a href="/admin/machine/networkinterface/{}/change"><code>{}</code> {}</a>',
            process.iface.id,
            str(process.iface.id)[:8],
            process.iface.iface or process.iface.ip_public or process.iface.ip_local,
        )

    @admin.display(description="ArchiveResult", ordering="archiveresult__plugin")
    def archiveresult_link(self, process):
        try:
            ar = process.archiveresult
        except ArchiveResult.DoesNotExist:
            return "-"
        return format_html(
            '<a href="/admin/core/archiveresult/{}/change">{} ← <code>{}</code></a>',
            ar.id,
            ar.snapshot.url[:50],
            ar.plugin,
        )

    @admin.display(description="Snapshot", ordering="archiveresult__snapshot__id")
    def snapshot_link(self, process):
        try:
            snapshot = process.archiveresult.snapshot
        except ArchiveResult.DoesNotExist:
            return "-"
        return format_html(
            '<a href="/admin/core/snapshot/{}/change"><code>{}</code></a>',
            snapshot.id,
            str(snapshot.id)[:8],
        )

    @admin.display(description="Crawl", ordering="archiveresult__snapshot__crawl__id")
    def crawl_link(self, process):
        try:
            crawl = process.archiveresult.snapshot.crawl
        except ArchiveResult.DoesNotExist:
            return "-"
        return format_html(
            '<a href="/admin/crawls/crawl/{}/change"><code>{}</code></a>',
            crawl.id,
            str(crawl.id)[:8],
        )

    @admin.display(description="Command", ordering="cmd")
    def cmd_str(self, process):
        if not process.cmd:
            return "-"
        # Compact the list-view rendering only — the change-page ``cmd_display``
        # still shows the full original ``process.cmd`` (and the DB row is
        # untouched). If the first argv token looks like an absolute path,
        # collapse it to its basename so a row like
        # ``/Users/.../.venv/bin/python -m archivebox foo`` reads as
        # ``python -m archivebox foo`` in the column.
        if isinstance(process.cmd, list):
            parts = [str(arg) for arg in process.cmd[:3]]
            if parts and (parts[0].startswith("/") or parts[0].startswith("~")):
                parts[0] = Path(parts[0]).name
            cmd = " ".join(parts)
            if len(process.cmd) > 3:
                cmd += " ..."
        else:
            cmd = str(process.cmd)
        return format_html('<code style="font-size: 0.9em;">{}</code>', cmd[:80])

    @admin.display(description="Status", ordering="status")
    def status_badge(self, process):
        # Pill-style badge matching the look of other admin status columns.
        # Color rules requested by the operator:
        #   RUNNING            → green
        #   EXITED, code == 0  → grey (clean exit)
        #   EXITED, code == 10 → grey (treated as a clean / "skipped" exit)
        #   EXITED, code other → red (failure)
        #   QUEUED / anything  → amber so it stands out without screaming
        status_value = str(process.status or "").lower()
        label = (process.get_status_display() or status_value or "?").upper()
        exit_code = process.exit_code
        if status_value == Process.StatusChoices.RUNNING:
            bg, fg = "light-dark(#16a34a, #81d7aa)", "var(--paper)"
        elif status_value == Process.StatusChoices.EXITED:
            if exit_code in (0, 10):
                bg, fg = "light-dark(#6b7280, var(--muted))", "var(--paper)"
            else:
                bg, fg = "light-dark(#dc2626, #ff9996)", "var(--paper)"
        else:
            bg, fg = "light-dark(#f59e0b, #edd195)", "var(--paper)"
        return format_html(
            '<span style="display:inline-block;background:{};color:{};'
            "padding:1px 6px;border-radius:3px;font-weight:800;font-size:11px;"
            'letter-spacing:0.3px;text-transform:uppercase;">{}</span>',
            bg,
            fg,
            label,
        )

    @admin.display(description="Duration", ordering="runtime_sort")
    def duration_display(self, process):
        return _format_process_duration_seconds(process.started_at, process.ended_at)

    @admin.display(description="Output", ordering="archiveresult__output_size")
    def output_summary(self, process):
        try:
            output_files = process.archiveresult.output_files or {}
        except ArchiveResult.DoesNotExist:
            output_files = {}

        if isinstance(output_files, str):
            try:
                output_files = json.loads(output_files)
            except (json.JSONDecodeError, TypeError, ValueError):
                output_files = {}

        file_count = 0
        total_bytes = 0

        if isinstance(output_files, dict):
            file_count = len(output_files)
            items = output_files.values()
        elif isinstance(output_files, (list, tuple, set)):
            file_count = len(output_files)
            items = output_files
        else:
            items = ()

        for metadata in items:
            if not isinstance(metadata, dict):
                continue
            size = metadata.get("size", 0)
            try:
                total_bytes += int(size or 0)
            except (TypeError, ValueError):
                continue

        file_label = "file" if file_count == 1 else "files"
        return format_html(
            '<code style="font-size: 0.9em;">{} {} • {}</code>',
            file_count,
            file_label,
            printable_filesize(total_bytes),
        )

    @admin.display(description="Command")
    def cmd_display(self, process):
        if not process.cmd:
            return "-"
        if isinstance(process.cmd, list):
            cmd = shlex.join(str(arg) for arg in process.cmd)
        else:
            cmd = str(process.cmd)
        return _render_copy_block(cmd)

    @admin.display(description="Environment")
    def env_display(self, process):
        env_text = env_to_dotenv_text(process.env)
        if not env_text:
            return "-"
        return _render_copy_block(env_text, multiline=True)

    @admin.display(description="Stdout")
    def stdout_display(self, process):
        if not process.stdout:
            return "-"
        return _render_copy_block(process.stdout, multiline=True)

    @admin.display(description="Stderr")
    def stderr_display(self, process):
        if not process.stderr:
            return "-"
        return _render_copy_block(process.stderr, multiline=True)

    @admin.display(description="ArchiveResult Output")
    def archiveresult_output_display(self, process):
        try:
            output = process.archiveresult.output_str
        except ArchiveResult.DoesNotExist:
            return "-"
        if not output:
            return "-"
        return _render_copy_block(output, multiline=True)


def register_admin(admin_site):
    admin_site.register(Machine, MachineAdmin)
    admin_site.register(NetworkInterface, NetworkInterfaceAdmin)
    admin_site.register(Binary, BinaryAdmin)
    admin_site.register(Process, ProcessAdmin)
