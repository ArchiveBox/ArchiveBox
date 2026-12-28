"""Read-only listings for models without a dedicated REST endpoint."""

from uuid import UUID

from django.contrib.auth.models import Group, User
from django.http import HttpRequest
from ninja import Router
from ninja.pagination import paginate

from archivebox.api.models import APIToken, Rule
from archivebox.api.v1_core import CustomPagination
from archivebox.core.models import ShareInvitation, SnapshotTag
from archivebox.crawls.models import CrawlSchedule
from archivebox.machine.models import ConfigSet, NetworkInterface, Process
from archivebox.storage.models import File

router = Router(tags=["List"])


# Select columns explicitly so credentials, commands, environment variables and
# rule payloads never enter the response, even when a model gains new fields.
@router.get("/machine/processes", response=list[dict])
@paginate(CustomPagination)
def get_processes(request: HttpRequest, machine_id: UUID | None = None, status: str = "", process_type: str = ""):
    rows = Process.objects.order_by("-id")
    if machine_id:
        rows = rows.filter(machine_id=machine_id)
    if status:
        rows = rows.filter(status=status)
    if process_type:
        rows = rows.filter(process_type=process_type)
    return rows.values(
        "id",
        "machine_id",
        "parent_id",
        "pid",
        "process_type",
        "worker_type",
        "status",
        "started_at",
        "ended_at",
        "exit_code",
    )


@router.get("/machine/networkinterfaces", response=list[dict])
@paginate(CustomPagination)
def get_networkinterfaces(request: HttpRequest, machine_id: UUID | None = None):
    rows = NetworkInterface.objects.order_by("-id")
    if machine_id:
        rows = rows.filter(machine_id=machine_id)
    return rows.values("id", "machine_id", "hostname", "iface", "ip_local", "ip_public", "modified_at")


@router.get("/machine/configsets", response=list[dict])
@paginate(CustomPagination)
def get_configsets(request: HttpRequest, process_id: UUID | None = None):
    rows = ConfigSet.objects.order_by("-id")
    if process_id:
        rows = rows.filter(process_id=process_id)
    return rows.values("id", "parent_id", "process_id", "created_at", "created_from_label", "created_from_id")


@router.get("/crawls/schedules", response=list[dict])
@paginate(CustomPagination)
def get_schedules(request: HttpRequest, search: str = ""):
    rows = CrawlSchedule.objects.order_by("-id")
    if search:
        rows = rows.filter(label__icontains=search)
    return rows.values("id", "template_id", "label", "schedule", "is_enabled", "created_by_id")


@router.get("/storage/files", response=list[dict])
@paginate(CustomPagination)
def get_files(request: HttpRequest, snapshot_id: UUID | None = None, archiveresult_id: UUID | None = None, search: str = ""):
    rows = File.objects.order_by("-id")
    if snapshot_id:
        rows = rows.filter(snapshot_id=snapshot_id)
    if archiveresult_id:
        rows = rows.filter(archiveresult_id=archiveresult_id)
    if search:
        rows = rows.filter(path__icontains=search)
    return rows.values("id", "snapshot_id", "archiveresult_id", "process_id", "path", "mimetype", "size")


@router.get("/rules", response=list[dict])
@paginate(CustomPagination)
def get_rules(request: HttpRequest, search: str = ""):
    rows = Rule.objects.all()
    if search:
        rows = rows.filter(name__icontains=search)
    return rows.values("id", "name", "enabled", "signal", "position", "folder_id", "any_folder", "last_success", "last_failure")


@router.get("/users", response=list[dict])
@paginate(CustomPagination)
def get_users(request: HttpRequest, search: str = ""):
    rows = User.objects.order_by("username")
    if search:
        rows = rows.filter(username__icontains=search)
    return rows.values("id", "username", "is_active", "is_staff", "is_superuser")


@router.get("/groups", response=list[dict])
@paginate(CustomPagination)
def get_groups(request: HttpRequest, search: str = ""):
    rows = Group.objects.order_by("name")
    if search:
        rows = rows.filter(name__icontains=search)
    return rows.values("id", "name")


@router.get("/apitokens", response=list[dict])
@paginate(CustomPagination)
def get_apitokens(request: HttpRequest):
    return APIToken.objects.order_by("-id").values("id", "created_by_id", "created_at", "expires", "restricted")


@router.get("/core/shareinvitations", response=list[dict])
@paginate(CustomPagination)
def get_shareinvitations(request: HttpRequest):
    return ShareInvitation.objects.order_by("-id").values("id", "created_by_id", "snapshot_id", "folder_id", "email")


@router.get("/core/snapshottags", response=list[dict])
@paginate(CustomPagination)
def get_snapshottags(request: HttpRequest, snapshot_id: UUID | None = None, tag_id: int | None = None):
    rows = SnapshotTag.objects.order_by("-id")
    if snapshot_id:
        rows = rows.filter(snapshot_id=snapshot_id)
    if tag_id is not None:
        rows = rows.filter(tag_id=tag_id)
    return rows.values("id", "snapshot_id", "tag_id")
