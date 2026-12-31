__package__ = "archivebox.machine"

from collections.abc import Sequence
from typing import cast
from django.contrib.auth.models import User
from archivebox.core.models import ArchiveResult
import json

from django.contrib import admin
from django.db import transaction
from django.shortcuts import redirect
from django.utils.html import format_html

from archivebox.core.admin_permissions import SuperuserAdminMixin
from archivebox.base_models.admin import BaseModelAdmin, ConfigEditorMixin
from archivebox.machine.env_util import env_to_dotenv_text
from archivebox.machine.forms import MachineAdminForm
from archivebox.machine.models import Binary, Machine, NetworkInterface, Process
from archivebox.misc.logging_util import printable_filesize

from django_machine_process import admin as machine_admin
from django_machine_process.admin import _render_copy_block


class MachineAdmin(ConfigEditorMixin, SuperuserAdminMixin, machine_admin.MachineAdmin, BaseModelAdmin):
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


class NetworkInterfaceAdmin(SuperuserAdminMixin, machine_admin.NetworkInterfaceAdmin, BaseModelAdmin):
    pass


class BinaryAdmin(SuperuserAdminMixin, machine_admin.BinaryAdmin, BaseModelAdmin):
    change_form_template = BaseModelAdmin.change_form_template
    change_list_template = "admin/machine/binary/change_list.html"


class ProcessChangeList(machine_admin.ProcessChangeList):
    def get_filters_params(self, params=None):
        filters = super().get_filters_params(params)
        if "worker_type__in" not in filters and filters.get("worker_type") in (["rule"], ["webhook"]):
            # Keep rule history and existing Process links usable across upgrades.
            del filters["worker_type"]
            filters["worker_type__in"] = ["rule,webhook"]
        return filters


def _process_fields[T](fields: Sequence[T], *, links_after: str = "machine_info") -> tuple[T | str, ...]:
    # Anchor extra fields to named columns so changes to the shared process
    # layout reach both the list and edit pages without copying either layout.
    result: list[T | str] = []
    for field in fields:
        if field == "binary_info":
            result.append("output_summary")
        result.append(field)
        if field == links_after:
            result.extend(("archiveresult_link", "snapshot_link", "crawl_link"))
        elif field == "exit_code" and "iface_link" in fields:
            result.append("url")
        elif field == "stderr_display":
            result.append("archiveresult_output_display")
    return tuple(result)


class ProcessAdmin(SuperuserAdminMixin, machine_admin.ProcessAdmin, BaseModelAdmin):
    change_form_template = BaseModelAdmin.change_form_template
    list_related = ("archiveresult__snapshot__crawl",)
    list_deferred = ("archiveresult__snapshot__crawl__urls", "archiveresult__snapshot__crawl__config")
    env_to_dotenv_text = staticmethod(env_to_dotenv_text)
    list_display = _process_fields(machine_admin.ProcessAdmin.list_display)
    sort_fields = _process_fields(machine_admin.ProcessAdmin.sort_fields)
    readonly_fields = _process_fields(machine_admin.ProcessAdmin.readonly_fields, links_after="iface_link")
    fieldsets = tuple(
        (title, {**options, "fields": _process_fields(options["fields"])}) for title, options in machine_admin.ProcessAdmin.fieldsets or ()
    )

    def get_changelist(self, request, **kwargs):
        return ProcessChangeList

    def binary_label(self, process):
        # The process queryset already joins the result for hooks whose
        # original argv no longer contains the script path.
        hook = process.hook_script_name or process.hook_name

        return f"{process.binary.name} {hook}" if hook else process.binary.name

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
