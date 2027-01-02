from django.http import HttpRequest
from ninja import Router, Schema

router = Router(tags=["Core Models"])


class SnapshotExportRequest(Schema):
    query: str | None = None
    directory: str | None = None
    share_action: str = "save"
    confirmation: str = ""


@router.get("/snapshots/export/{format}", auth=None, url_name="snapshot_export")
def snapshot_export(request: HttpRequest, format: str):
    from archivebox.exports.views import snapshot_export_view

    return snapshot_export_view(request, format=format, api=True)


@router.post("/snapshots/export/{format}", auth=None, url_name="start_snapshot_export")
def start_snapshot_export(request: HttpRequest, format: str, data: SnapshotExportRequest):
    from archivebox.exports.views import snapshot_export_view
    from django.http import QueryDict

    # Preserve explicit credentials in headers/GET for authentication, never in job arguments.
    if data.query is not None:
        query = QueryDict(data.query, mutable=True)
        for key, values in request.GET.lists():
            query.setlist(key, values)
        setattr(request, "GET", query)
    setattr(request, "POST", QueryDict(mutable=True))
    request.POST["share_action"] = data.share_action
    request.POST["confirmation"] = data.confirmation
    if data.directory is not None:
        request.POST["directory"] = data.directory
    return snapshot_export_view(request, format=format, api=True)


@router.get("/snapshots/exports/{process_id}", auth=None, url_name="snapshot_export_job")
def snapshot_export_job(request: HttpRequest, process_id: str):
    from archivebox.exports.views import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, api=True)


@router.get("/snapshots/exports/{process_id}/download/", auth=None, url_name="download_snapshot_export")
def download_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.exports.views import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="download", api=True)


@router.post("/snapshots/exports/{process_id}/cancel/", auth=None, url_name="cancel_snapshot_export")
def cancel_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.exports.views import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="cancel", api=True)


@router.post("/snapshots/exports/{process_id}/next/", auth=None, url_name="next_snapshot_export")
def next_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.exports.views import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="next", api=True)
