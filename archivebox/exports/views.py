"""Derived snapshot exports shared by library views, API requests and the CLI."""

import json
import logging
from asyncio import to_thread
from copy import copy
from pathlib import Path
from tempfile import TemporaryFile

from archivebox.exports.export_formats import ARCHIVE_FILES, ARCHIVE_FORMATS, MAX_ARCHIVE_BYTES, METADATA_FORMATS, RECORD_FORMATS
from archivebox.misc.serve_static import RangedFileReader, _is_asgi_request, _stream_ranged_file_async
from django.contrib.admin.options import IncorrectLookupParameters
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import SuspiciousOperation, ValidationError
from django.core.signing import BadSignature
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .queryset import export_queryset, get_export_queryset, normalize_export_query, selection_digest


def model_export_response(request, queryset, format, *, name):
    from archivebox.core.models import Snapshot

    snapshots = issubclass(queryset.model, Snapshot)
    types = METADATA_FORMATS if snapshots else RECORD_FORMATS
    if format not in types:
        return HttpResponseBadRequest("Choose json, jsonl, csv, or tsv.")
    content_type = types[format]
    if not snapshots or format != "jsonl":
        content_type += "; charset=utf-8"
    filename = "" if format == "rss" else f"{name}.{format}"

    # Keep the generated body off the Python heap and finish the database read
    # before sending headers. The anonymous tempfile is never a download path.
    spool = TemporaryFile()
    try:
        if own_stream := getattr(request, "scope", {}).get("archivebox.own_response_stream"):

            async def close_spool():
                await to_thread(spool.close)

            own_stream(close_spool)

        with open(spool.fileno(), "w", encoding="utf-8", newline="", closefd=False) as output:
            export_queryset(queryset, format, output=output, request=request)
        if request.method == "HEAD":
            response = HttpResponse(content_type=content_type, headers={"Content-Length": str(spool.tell())})
            if filename:
                response["Content-Disposition"] = f'attachment; filename="{filename}"'
            spool.close()
            response["Cache-Control"] = "no-store"
            return response

        spool.seek(0)
        response = FileResponse(spool, content_type=content_type, as_attachment=bool(filename), filename=filename)
        response["Cache-Control"] = "no-store"
        if _is_asgi_request(request):
            # FileResponse retains the closer, but Django ASGI must not buffer
            # its default synchronous iterator into a list before sending it.
            response.streaming_content = _stream_ranged_file_async(RangedFileReader(spool))
        return response
    except BaseException:
        spool.close()
        raise


def _principal(request, *, session_authorized=False):
    from archivebox.api.auth import auth_using_token, token_from_request
    from archivebox.config.common import get_request_config
    from archivebox.core.permissions import can_view_snapshots, is_admin_user

    key = token_from_request(request)
    if key:
        user = auth_using_token(key, request=request, allow_restricted=True, allow_nonstaff=True)
        if user is None:
            return None, HttpResponse(status=401)
        # Snapshot grants never authorize exports. Use the same public selection
        # as a signed-out reader, even if the browser also sent a staff cookie.
        if not user.is_staff or getattr(request, "_api_token").restricted:
            request.user = AnonymousUser()
            session_authorized = False
        else:
            session_authorized = True
            request.user = user
    if not session_authorized or (not request.user.is_staff and request.GET.get("public_only") == "1"):
        # A feed, preview or completed download must follow the current
        # library setting, even if the export started before it changed.
        if not is_admin_user(request) and not get_request_config(request).PUBLIC_INDEX:
            return None, HttpResponse(status=401)
        return AnonymousUser(), None
    else:
        user = request.user
    selected = copy(request)
    selected.user = user
    if not can_view_snapshots(selected):
        return None, HttpResponse(status=403)
    # Export URLs and request telemetry must use the same identity that passed
    # authorization, including tokens on these explicitly public API routes.
    request.user = user
    return user, None


def _job_urls(process, *, api=False):
    base = f"/api/v1/core/snapshots/exports/{process.pk}" if api else reverse("admin:core_snapshot_export_job", args=[process.pk])
    return {
        "status_url": base,
        "download_url": base.rstrip("/") + "/download/",
        "cancel_url": base.rstrip("/") + "/cancel/",
        "next_url": base.rstrip("/") + "/next/",
    }


def _export_filename(process):
    from django.utils.text import get_valid_filename

    format = process.cmd[process.cmd.index("--format") + 1]
    if format not in ARCHIVE_FILES:
        return ""
    extension = ARCHIVE_FILES[format].split(".")[-1]
    # The frozen selection date stays the same across all parts. Sharing this
    # name with Content-Disposition keeps the button and actual file identical.
    before = parse_datetime(process.cmd[process.cmd.index("--before") + 1]) if "--before" in process.cmd else None
    date = (before or process.created_at).strftime("%Y%m%d")
    domain = get_valid_filename(process.export_report.get("domain") or "snapshots")
    part = process.export_report.get("part", 0)
    suffix = f"-part-{part:03d}" if part > 1 or process.export_report.get("remaining", 0) > 0 else ""
    return f"{date}_{domain}{suffix}.{extension}"


def _job_data(process, *, api=False):
    from archivebox.machine.models import Process
    from django.db.models import Q

    ahead = 0
    if process.status == Process.StatusChoices.QUEUED:
        # Count across users and formats, without exposing anyone else's jobs.
        ahead = (
            Process.objects.filter(machine_id=process.machine_id, worker_type="site-export")
            .filter(
                Q(status=Process.StatusChoices.RUNNING)
                | (
                    Q(status=Process.StatusChoices.QUEUED)
                    & (Q(created_at__lt=process.created_at) | Q(created_at=process.created_at, id__lt=process.pk))
                ),
            )
            .count()
        )
    public = "--public-only" in process.cmd
    report = process.export_report
    if public:
        # Public progress needs counts, never the worker's paths, diagnostic
        # output or the digest used to authorize a completed download.
        fields = {
            "format",
            "complete",
            "snapshots",
            "total_snapshots",
            "pages",
            "total_pages",
            "total_recordings",
            "bytes",
            "total_bytes",
            "part",
            "remaining",
            "remaining_snapshots",
            "remaining_parts",
            "max_bytes",
        }
        report = {key: value for key, value in report.items() if key in fields}
    return {
        "id": str(process.pk),
        "format": process.cmd[process.cmd.index("--format") + 1],
        "started_at": process.started_at,
        "ended_at": process.ended_at,
        "delete_at": process.delete_at,
        "status": process.status,
        "queued_ahead": ahead,
        "timeout": process.timeout,
        "exit_code": process.exit_code,
        "result": report,
        "filename": _export_filename(process),
        "can_cancel": not public,
        **_job_urls(process, api=api),
    }


@never_cache
@require_GET
def snapshot_export_jobs_view(request):
    from archivebox.exports.export_service import recent_export_jobs

    user, error = _principal(request, session_authorized=request.user.is_authenticated)
    if error is not None:
        return error
    if not user or not user.is_authenticated:
        return HttpResponse(status=403)
    jobs = recent_export_jobs(user)
    # Earlier parts remain downloadable. Only the newest one can advance.
    parents = {job.parent_id for job in jobs}
    downloads = []
    for job in jobs:
        data = _job_data(job)
        if job.pk in parents:
            data["next_url"] = None
        downloads.append(data)
    return JsonResponse({"jobs": downloads})


@never_cache
def snapshot_export_view(request, format, *, api=False):
    from archivebox.config import CONSTANTS

    if format not in METADATA_FORMATS and format not in ARCHIVE_FORMATS:
        return HttpResponse(status=404)
    allowed_methods = ["GET", "HEAD", "POST"] if format in ARCHIVE_FORMATS else ["GET", "HEAD"]
    if request.method not in allowed_methods:
        from django.http import HttpResponseNotAllowed

        return HttpResponseNotAllowed(allowed_methods)
    user, error = _principal(
        request,
        session_authorized=request.user.is_authenticated,
    )
    if error is not None:
        return error
    assert user is not None
    public_only = not user.is_authenticated or request.GET.get("public_only") == "1"
    if public_only and format == "html":
        return HttpResponse(status=403)
    query = normalize_export_query(request.GET)
    try:
        snapshots = get_export_queryset(
            query,
            user=user,
            public_only=public_only,
            config=getattr(request, "archivebox_config", None),
            request=request,
        )
    except (IncorrectLookupParameters, SuspiciousOperation, ValidationError, ValueError):
        return HttpResponseBadRequest("Invalid snapshot filters.")
    if format not in ARCHIVE_FORMATS:
        response = model_export_response(request, snapshots, format, name="snapshots")
        response["Referrer-Policy"] = "no-referrer"
        if getattr(snapshots, "search_partial", False):
            response["X-ArchiveBox-Search-Partial"] = "1"
        return response
    from archivebox.exports.export_service import (
        export_directory,
        export_jobs,
        export_log_prefix,
        export_question,
        export_signer,
        launch_export,
    )

    if date := query.get("crawl_date"):
        from archivebox.search.query import crawl_date_filters

        # Workers have no browser timezone cookie. Freeze both boundaries
        # before queueing so a late-night crawl stays in the same export.
        try:
            bounds = crawl_date_filters(date)
        except ValueError:
            return HttpResponseBadRequest("Invalid crawl date.")
        query["crawl_date"] = f"{bounds['created_at__gte'].isoformat()}/{bounds['created_at__lt'].isoformat()}"

    if request.method == "POST":
        from archivebox.api.auth import token_from_request

        if public_only and request.POST.get("share_action", "save") != "save":
            return HttpResponse(status=403)
        if not public_only and not token_from_request(request):
            from django.middleware.csrf import CsrfViewMiddleware

            rejected = CsrfViewMiddleware(lambda request: HttpResponse()).process_view(request, snapshot_export_view, (), {})
            if rejected:
                return rejected
        directory = request.POST.get("directory") if not public_only else None
        if directory and not Path(directory).is_absolute():
            return HttpResponseBadRequest("Enter an absolute server directory path.")
        from archivebox.core.share_review import confirm_share

        try:
            parent = export_directory(directory or str(CONSTANTS.DATA_DIR / "exports"), format)
            signer = export_signer(export_log_prefix(query=query, user=user, public_only=public_only), format, parent)
            approval, result = confirm_share(
                request,
                snapshots,
                destination=export_question(format),
                signer=signer,
            )
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))
        # A public job is downloadable by anyone with its URL. A visitor
        # cannot consent to publishing another person's logins.
        if public_only and result:
            return HttpResponse("Export these captures from the signed-in Library.", status=403, content_type="text/plain")
        if result:
            return JsonResponse(result)
        try:
            process = launch_export(
                query=query.urlencode(),
                user=user if user.is_authenticated else None,
                public_only=public_only,
                directory=str(parent),
                approval=approval,
                format=format,
                max_bytes=MAX_ARCHIVE_BYTES if format in ARCHIVE_FILES else None,
                parts=True,
            )
        except (ValueError, OSError):
            logging.getLogger(__name__).exception("Unable to start snapshot export")
            return HttpResponseBadRequest("Unable to start export.")
        process.export_report = {"destination": process.cmd[process.cmd.index("--destination") + 1], "format": format}
        return JsonResponse(_job_data(process, api=api), status=202)
    jobs = export_jobs(query=query.urlencode(), user=user if user.is_authenticated else None, public_only=public_only)
    return JsonResponse(
        {"format": format, "query": query.urlencode(), "count": snapshots.count(), "jobs": [_job_data(job, api=api) for job in jobs]},
    )


@never_cache
def snapshot_export_job_view(request, process_id, *, action="status", api=False):
    from archivebox.exports.export_service import export_approval, export_jobs, export_log_prefix
    from archivebox.machine.models import Process

    try:
        process = get_object_or_404(Process.objects.defer("stdout", "stderr"), pk=process_id, worker_type="site-export")
    except (Http404, ValidationError, ValueError):
        return HttpResponse(status=404)
    args = process.cmd

    def value(name, default=""):
        return args[args.index(name) + 1] if name in args else default

    query = value("--query")
    public_only = "--public-only" in args
    user, error = _principal(request, session_authorized=not public_only)
    if error is not None:
        return error
    assert user is not None
    if not public_only and (not user.is_authenticated or str(user.pk) != value("--user")):
        return HttpResponse(status=403)
    principal = user if not public_only else None
    if public_only and value("--user"):
        from django.contrib.auth import get_user_model

        # A signed-in user can request a public-only export. Its logs retain
        # that owner even when an anonymous viewer follows the public job URL.
        principal = get_user_model().objects.filter(pk=value("--user")).first()
    if not process.pwd.startswith(export_log_prefix(query=query, user=principal, public_only=public_only)):
        return HttpResponse(status=404)
    jobs = export_jobs(query=query, user=principal, public_only=public_only, process_id=process.pk)
    process = next((job for job in jobs if job.pk == process.pk), None)
    if process is None:
        return HttpResponse(status=404)
    approval = ""
    if action in {"download", "next"}:
        # An old job or a missing grant is never proof of review, even
        # for a superuser following a saved download link.
        try:
            approval, _ = export_approval(process)
        except (BadSignature, OSError, ValueError):
            return HttpResponse("Review these snapshots and export again.", status=409)
    if action in {"cancel", "next"}:
        if request.method != "POST":
            from django.http import HttpResponseNotAllowed

            return HttpResponseNotAllowed(["POST"])
        if public_only and action == "cancel":
            return HttpResponse(status=403)
        from archivebox.api.auth import token_from_request

        if not public_only and not token_from_request(request):
            from django.middleware.csrf import CsrfViewMiddleware

            rejected = CsrfViewMiddleware(lambda request: HttpResponse()).process_view(request, snapshot_export_job_view, (), {})
            if rejected:
                return rejected
        if action == "next":
            import fcntl

            from archivebox.exports.export_service import launch_export

            if process.status != Process.StatusChoices.EXITED or process.exit_code != 0 or not process.export_report.get("remaining"):
                return HttpResponse("No remaining part is ready to export.", status=409)
            # Two clicks/tabs must enqueue only one continuation. This short
            # per-job lock is independent of the lock held by a running writer.
            with (Path(process.pwd) / "next.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                following = Process.objects.filter(parent=process, worker_type="site-export").first()
                if following is None:
                    following = launch_export(
                        query=query,
                        user=principal,
                        public_only=public_only,
                        directory=str(Path(value("--destination")).parent),
                        format=value("--format"),
                        max_bytes=int(value("--max-bytes", str(MAX_ARCHIVE_BYTES))),
                        previous=process,
                        approval=approval,
                        parts=True,
                    )
                following = export_jobs(query=query, user=principal, public_only=public_only, process_id=following.pk)[0]
                following.export_report.setdefault("part", process.export_report.get("part", 1) + 1)
                return JsonResponse(_job_data(following, api=api), status=202)
        process.kill()
        return JsonResponse(_job_data(process, api=api))
    if request.method not in {"GET", "HEAD"}:
        from django.http import HttpResponseNotAllowed

        return HttpResponseNotAllowed(["GET", "HEAD"])
    if action == "download":
        if process.status != Process.StatusChoices.EXITED or process.exit_code != 0:
            return HttpResponse("Export is not complete.", status=409)
        from archivebox.exports.export_service import export_file

        file = export_file(process)
        if file is None or file.stat().st_size > MAX_ARCHIVE_BYTES:
            return HttpResponse(status=404)
        # A finished archive may predate a grant revocation or contain rows
        # selected by an older worker. Check the saved selection before serving it.
        if public_only or not user.is_superuser:
            cutoff = parse_datetime(value("--before"))
            if cutoff is None:
                return HttpResponse(status=404)
            snapshots = get_export_queryset(
                query,
                user=user,
                public_only=public_only,
                config=getattr(request, "archivebox_config", None),
                selection_before=cutoff,
            )
            if "--parts" in args:
                selection_file = file.parent / "selection.json"
                if selection_file.is_symlink() or not selection_file.is_file():
                    return HttpResponse(status=404)
                ids = set(json.loads(selection_file.read_text())["ids"])
                digest = selection_digest(pk for pk in snapshots.values_list("pk", flat=True).iterator(chunk_size=1000) if str(pk) in ids)
            else:
                digest = selection_digest(snapshots, stream_queryset=True)
            if process.export_report.get("selection_digest") != digest:
                return HttpResponse("The selection changed. Export it again.", status=409)
        stream = file.open("rb")
        response = FileResponse(stream, as_attachment=True, filename=_export_filename(process))
        # Django otherwise buffers the synchronous file iterator under ASGI.
        if _is_asgi_request(request):
            response.streaming_content = _stream_ranged_file_async(RangedFileReader(stream))
        return response
    return JsonResponse(_job_data(process, api=api))
