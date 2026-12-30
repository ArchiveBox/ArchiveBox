__package__ = "archivebox.api"

from collections.abc import Callable
from django.core.files.uploadedfile import UploadedFile
import math
import json
import mimetypes
import re
from html import unescape
from functools import partial
from shutil import copyfileobj
from tempfile import TemporaryFile
from collections import defaultdict
from pathlib import Path, PurePosixPath
from uuid import UUID
from typing import Union, Any, Annotated, cast
from datetime import datetime

from django.db import IntegrityError, transaction
from django.db.models import Exists, Model, OuterRef, Prefetch, Q
from django.http import HttpRequest, HttpResponse
from django.http.multipartparser import MultiPartParser, MultiPartParserError
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist, ValidationError
from django.core.files.storage import FileSystemStorage
from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.feedgenerator import Rss201rev2Feed
from django.utils.xmlutils import SimplerXMLGenerator

from ninja import Router, Schema, FilterLookup, FilterSchema, Query, Form
from ninja.pagination import paginate, PaginationBase
from ninja.errors import HttpError
from ninja.security import django_auth_is_staff
from pydantic import field_serializer, model_serializer, model_validator

from archivebox.core.models import Folder, Snapshot, SnapshotQuerySet, ArchiveResult, Tag, apply_explicit_status
from archivebox.core.permissions import discoverable_snapshots_queryset, is_admin_user, personal_snapshots, public_snapshots_queryset
from archivebox.api.auth import API_AUTH_METHODS, authenticated_user_from_request, snapshot_token_auth
from archivebox.config.common import get_request_config
from archivebox.core.routes_util import (
    build_snapshot_detail_path,
    build_web_url,
    get_admin_base_url,
    get_api_base_url,
    get_snapshot_base_url,
)
from archivebox.misc.util import equivalent_urls, validate_url_length
from archivebox.core.tag_util import (
    add_snapshot_counts,
    build_tag_cards,
    delete_tag as delete_tag_record,
    get_matching_tags,
    get_or_create_tag,
    get_tag_by_ref,
    normalize_created_by_filter,
    normalize_created_year_filter,
    normalize_has_snapshots_filter,
    normalize_tag_sort,
    rename_tag as rename_tag_record,
)
from archivebox.crawls.models import Crawl
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.api.v1_crawls import CrawlSchema, get_crawl_by_ref
from archivebox.api.v1_folders import router as folders_router
from archivebox.search.config import get_search_mode, get_search_mode_backend
from archivebox.search.query import apply_snapshot_search
from archivebox.core.snapshot_status import normalize_snapshot_status


router = Router(tags=["Core Models"])


class SnapshotExportRequest(Schema):
    query: str | None = None
    directory: str | None = None


@router.get("/snapshots/export/{format}", auth=None, url_name="snapshot_export")
def snapshot_export(request: HttpRequest, format: str):
    from archivebox.core.exports import snapshot_export_view

    return snapshot_export_view(request, format=format, api=True)


@router.post("/snapshots/export/{format}", auth=None, url_name="start_snapshot_export")
def start_snapshot_export(request: HttpRequest, format: str, data: SnapshotExportRequest):
    from django.http import QueryDict
    from archivebox.core.exports import snapshot_export_view

    # Preserve explicit credentials in headers/GET for authentication, never in job arguments.
    if data.query is not None:
        query = QueryDict(data.query, mutable=True)
        for key, values in request.GET.lists():
            query.setlist(key, values)
        setattr(request, "GET", query)
    setattr(request, "POST", QueryDict(mutable=True))
    if data.directory is not None:
        request.POST["directory"] = data.directory
    return snapshot_export_view(request, format=format, api=True)


@router.get("/snapshots/exports/{process_id}", auth=None, url_name="snapshot_export_job")
def snapshot_export_job(request: HttpRequest, process_id: str):
    from archivebox.core.exports import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, api=True)


@router.get("/snapshots/exports/{process_id}/download/", auth=None, url_name="download_snapshot_export")
def download_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.core.exports import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="download", api=True)


@router.post("/snapshots/exports/{process_id}/cancel/", auth=None, url_name="cancel_snapshot_export")
def cancel_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.core.exports import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="cancel", api=True)


@router.post("/snapshots/exports/{process_id}/next/", auth=None, url_name="next_snapshot_export")
def next_snapshot_export(request: HttpRequest, process_id: str):
    from archivebox.core.exports import snapshot_export_job_view

    return snapshot_export_job_view(request, process_id, action="next", api=True)


ARCHIVERESULT_UPLOAD_HOOK_NAME = Snapshot.BROWSER_EXTENSION_UPLOAD_HOOK_NAME
ARCHIVERESULT_UPLOAD_PLUGIN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class CustomPagination(PaginationBase):
    class Input(PaginationBase.Input):
        limit: int = 200
        offset: int = 0
        page: int = 0

    class Output(PaginationBase.Output):
        count: int
        total_items: int
        total_pages: int
        page: int
        limit: int
        offset: int
        num_items: int
        items: list[Any]

    def paginate_queryset(self, queryset, pagination: Input, request: HttpRequest, **params):
        limit = min(pagination.limit, 500)
        offset = pagination.offset or (pagination.page * limit)
        total = queryset.values("pk").distinct().count() if queryset.query.distinct else queryset.count()
        total_pages = math.ceil(total / limit)
        current_page = math.ceil(offset / (limit + 1))
        items = queryset[offset : offset + limit]
        return {
            "count": total,
            "total_items": total,
            "total_pages": total_pages,
            "page": current_page,
            "limit": limit,
            "offset": offset,
            "num_items": len(items),
            "items": items,
        }


### ArchiveResult #########################################################################


class MinimalArchiveResultSchema(Schema):
    TYPE: str = "core.models.ArchiveResult"
    id: UUID
    created_at: datetime | None
    modified_at: datetime | None
    created_by_id: str
    created_by_username: str
    status: str
    retry_at: datetime | None = None
    plugin: str
    hook_name: str
    process_id: UUID | None
    cmd_version: str | None
    cmd: list[str] | None
    pwd: str | None
    output_str: str
    output_json: dict[str, Any] | None
    output_files: dict[str, dict[str, Any]] | None
    output_size: int
    output_mimetypes: str
    start_ts: datetime | None
    end_ts: datetime | None

    @staticmethod
    def resolve_created_by_id(obj):
        return str(obj.created_by.pk)

    @staticmethod
    def resolve_created_by_username(obj) -> str:
        return obj.created_by.username

    @staticmethod
    def resolve_output_files(obj):
        return obj.output_file_map()

    @staticmethod
    def resolve_output_mimetypes(obj) -> str:
        mime_sizes: dict[str, int] = defaultdict(int)
        for metadata in obj.output_file_map().values():
            if not isinstance(metadata, dict):
                continue
            mimetype = str(metadata.get("mimetype") or "").strip()
            try:
                size = max(int(metadata.get("size") or 0), 0)
            except (TypeError, ValueError):
                size = 0
            if mimetype and size:
                mime_sizes[mimetype] += size
        if mime_sizes:
            return ",".join(mime for mime, _size in sorted(mime_sizes.items(), key=lambda item: item[1], reverse=True))
        return obj.output_mimetypes or ""


class ArchiveResultSchema(MinimalArchiveResultSchema):
    TYPE: str = "core.models.ArchiveResult"
    snapshot_id: UUID
    snapshot_timestamp: str
    snapshot_url: str
    snapshot_tags: list[str]

    @staticmethod
    def resolve_snapshot_timestamp(obj):
        return obj.snapshot.timestamp

    @staticmethod
    def resolve_snapshot_url(obj):
        return obj.snapshot.url

    @staticmethod
    def resolve_snapshot_id(obj):
        return obj.snapshot_id

    @staticmethod
    def resolve_snapshot_tags(obj):
        return sorted(tag.name for tag in obj.snapshot.tags.all())


class ArchiveResultFilterSchema(FilterSchema):
    id: Annotated[str | None, FilterLookup(["id__startswith", "snapshot__id__startswith", "snapshot__timestamp__startswith"])] = None
    search: Annotated[
        str | None,
        FilterLookup(
            [
                "snapshot__url__icontains",
                "snapshot__title__icontains",
                "snapshot__tags__name__icontains",
                "plugin",
                "output_str__icontains",
                "id__startswith",
                "snapshot__id__startswith",
                "snapshot__timestamp__startswith",
            ],
        ),
    ] = None
    snapshot_id: Annotated[str | None, FilterLookup(["snapshot__id__startswith", "snapshot__timestamp__startswith"])] = None
    snapshot_url: Annotated[str | None, FilterLookup("snapshot__url__icontains")] = None
    snapshot_tag: Annotated[str | None, FilterLookup("snapshot__tags__name__icontains")] = None
    status: Annotated[str | None, FilterLookup("status")] = None
    output_str: Annotated[str | None, FilterLookup("output_str__icontains")] = None
    plugin: Annotated[str | None, FilterLookup("plugin__icontains")] = None
    hook_name: Annotated[str | None, FilterLookup("hook_name__icontains")] = None
    process_id: Annotated[str | None, FilterLookup("process__id__startswith")] = None
    cmd: Annotated[str | None, FilterLookup("cmd__0__icontains")] = None
    pwd: Annotated[str | None, FilterLookup("pwd__icontains")] = None
    cmd_version: Annotated[str | None, FilterLookup("cmd_version")] = None
    created_at: Annotated[datetime | None, FilterLookup("created_at")] = None
    created_at__gte: Annotated[datetime | None, FilterLookup("created_at__gte")] = None
    created_at__lt: Annotated[datetime | None, FilterLookup("created_at__lt")] = None


def _with_archiveresult_processes(queryset, *, nested=False):
    # cmd/pwd/version delegate to Process and Binary. Without this join a full
    # capture's metadata response performs two extra indexed lookups per hook
    # (roughly 100 queries), despite the initial Snapshot UUID lookup being fast.
    # Logs and the hydrated hook environment are not response fields; loading
    # those potentially large values would replace round trips with excess I/O.
    queryset = queryset.select_related("process__binary").defer(
        "process__stdout",
        "process__stderr",
        "process__env",
        "process__binary__overrides",
    )
    # The reverse manager and Prefetch both attach the existing parent for
    # nested results. Joining it again hydrates a snapshot, crawl and owner
    # for every hook, even when they all belong to one capture.
    if nested:
        return queryset
    return queryset.select_related("snapshot__crawl__created_by").defer("snapshot__crawl__urls")


@router.get("/archiveresults", response=list[ArchiveResultSchema], url_name="get_archiveresult")
@paginate(CustomPagination)
def get_archiveresults(request: HttpRequest, filters: Query[ArchiveResultFilterSchema]):
    """List all ArchiveResult entries matching these filters."""
    queryset = filters.filter(
        _with_archiveresult_processes(ArchiveResult.objects.all()).prefetch_related("snapshot__tags"),
    )
    if filters.search or filters.snapshot_tag:
        return queryset.distinct()
    return queryset


def _uuid_ref_query(field_name: str, ref: str) -> Q:
    raw_ref = str(ref or "").strip()
    try:
        parsed_uuid = UUID(raw_ref)
    except (TypeError, ValueError):
        query = Q(**{f"{field_name}__startswith": raw_ref})
        if raw_ref:
            query |= Q(**{f"{field_name}__icontains": raw_ref})
        normalized_ref = raw_ref.replace("-", "")
        if normalized_ref and normalized_ref != raw_ref:
            query |= Q(**{f"{field_name}__startswith": normalized_ref})
            query |= Q(**{f"{field_name}__icontains": normalized_ref})
        return query
    # An exact UUID cannot need a substring fallback. OR-ing it with LIKE
    # prevents an indexed lookup and made Cabbage metadata reads take seconds.
    return Q(**{field_name: parsed_uuid})


@router.get("/archiveresult/{archiveresult_id}", response=ArchiveResultSchema, url_name="get_archiveresult")
def get_archiveresult(request: HttpRequest, archiveresult_id: str):
    """Get a specific ArchiveResult by id."""
    return (
        _with_archiveresult_processes(ArchiveResult.objects.all())
        .prefetch_related("snapshot__tags")
        .get(_uuid_ref_query("id", archiveresult_id))
    )


def _normalize_uploaded_archiveresult_plugin(plugin: str) -> str:
    normalized = str(plugin or "").strip().strip("/")
    if normalized in (".", "..") or not ARCHIVERESULT_UPLOAD_PLUGIN_RE.fullmatch(normalized):
        raise HttpError(400, "Invalid ArchiveResult plugin name")
    return normalized


def _normalize_uploaded_archiveresult_output_path(output_path: str, *, filename: str | None) -> str:
    raw_path = str(output_path or filename or "").strip().replace("\\", "/")
    if not raw_path:
        raise HttpError(400, "ArchiveResult output path is required")

    path = PurePosixPath(raw_path)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise HttpError(400, "Invalid ArchiveResult output path")

    return str(path)


def _parse_archiveresult_output_json(output_json: str | None) -> dict[str, Any] | None:
    if not output_json:
        return None
    try:
        parsed = json.loads(output_json)
    except json.JSONDecodeError as err:
        raise HttpError(400, "ArchiveResult output_json must be valid JSON") from err
    if parsed is None:
        return None
    if not isinstance(parsed, dict):
        raise HttpError(400, "ArchiveResult output_json must be a JSON object")
    return parsed


def _get_archiveresult_upload_data(request: HttpRequest):
    cached = request.__dict__.get("_archiveresult_upload_data")
    if cached is not None:
        return cached

    if (request.method or "").upper() == "PATCH" and (request.content_type or "").startswith("multipart/"):
        try:
            data = MultiPartParser(request.META, request, request.upload_handlers, request.encoding).parse()
        except MultiPartParserError as err:
            raise HttpError(400, f"Invalid ArchiveResult multipart upload: {err}") from err
    else:
        data = (request.POST, request.FILES)

    setattr(request, "_archiveresult_upload_data", data)
    return data


def _get_archiveresult_upload_files(request: HttpRequest, *, allow_empty: bool = False) -> list[UploadedFile]:
    _post, request_files = _get_archiveresult_upload_data(request)
    files = [*request_files.getlist("files"), *request_files.getlist("file")]
    if not files and not allow_empty:
        raise HttpError(400, "At least one ArchiveResult file is required")
    return files


def _get_archiveresult_upload_form_values(request: HttpRequest, *field_names: str) -> list[str]:
    request_post, _files = _get_archiveresult_upload_data(request)
    values: list[str] = []
    for field_name in field_names:
        values.extend(str(value) for value in request_post.getlist(field_name))
    if len(values) == 1:
        value = values[0].strip()
        if value.startswith("["):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
    return values


def _get_archiveresult_upload_form_value(request: HttpRequest, *field_names: str) -> str:
    request_post, _files = _get_archiveresult_upload_data(request)
    for field_name in field_names:
        value = request_post.get(field_name)
        if value is not None:
            return str(value)
    return ""


def _parse_archiveresult_upload_int(value: str, field_name: str, *, default: int | None = None) -> int:
    if value == "" and default is not None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as err:
        raise HttpError(400, f"ArchiveResult {field_name} must be an integer") from err
    if parsed < 0:
        raise HttpError(400, f"ArchiveResult {field_name} must be non-negative")
    return parsed


def _summarize_archiveresult_output_files(output_files: dict[str, dict[str, Any]]) -> tuple[int, str]:
    from abx_dl.output_files import OutputManifest

    manifest = OutputManifest.from_value(output_files)
    return manifest.total_size, ",".join(manifest.mimetypes)


def _get_snapshot_by_ref(snapshot_id: str, *, owner=None):
    # Snapshot metadata needs the owner/persona, not a potentially multi-MB
    # crawl intake. Keep polling an individual snapshot independent of its size.
    queryset = Snapshot.objects.select_related("crawl__created_by", "crawl__persona", "folder").defer("crawl__urls")
    if owner is not None:
        queryset = queryset.filter(personal_snapshots(owner))
    try:
        try:
            full_id = UUID(snapshot_id)
        except (TypeError, ValueError):
            pass
        else:
            return queryset.get(pk=full_id)
        try:
            return queryset.get(_uuid_ref_query("id", snapshot_id) | Q(timestamp__startswith=snapshot_id))
        except Snapshot.DoesNotExist:
            return queryset.get(_uuid_ref_query("id", snapshot_id))
    except Snapshot.DoesNotExist as err:
        raise HttpError(404, "Snapshot not found") from err


def _queue_archiveresult_snapshot_maintenance(snapshot: Snapshot) -> None:
    """
    Mark an uploaded ArchiveResult's Snapshot as dirty without finalizing it.

    Upload API handlers are allowed to persist files and ArchiveResult rows, but
    Snapshot save() side effects, sealing, symlink creation, and index/details
    rewrites belong to the runner. retry_at is the scheduler signal the runner
    already watches, so only bump rows that are final or otherwise invisible.
    """
    # ArchiveResult.save() updates parent snapshot health/mtime before this
    # helper runs. Re-read the scheduler columns so the short CAS update below
    # does not lose to our own earlier ArchiveResult write.
    snapshot = Snapshot.objects.only("id", "status", "retry_at", "downloaded_at", "modified_at").get(id=snapshot.id)
    now = timezone.now()
    updates = {"modified_at": now}
    if snapshot.downloaded_at is None:
        updates["downloaded_at"] = now
    if snapshot.status == Snapshot.StatusChoices.SEALED or snapshot.retry_at is None:
        updates["retry_at"] = now
    snapshot.safe_update(updates, refresh=False)


def _write_archiveresult_files(
    request: HttpRequest,
    snapshot: Snapshot,
    plugin_name: str,
    *,
    existing_output_files: dict[str, dict[str, Any]] | None = None,
    allow_empty: bool = False,
) -> dict[str, dict[str, Any]]:
    plugin_name = _normalize_uploaded_archiveresult_plugin(plugin_name)
    files = _get_archiveresult_upload_files(request, allow_empty=allow_empty)
    output_paths = _get_archiveresult_upload_form_values(request, "output_paths", "output_path")
    mime_types = _get_archiveresult_upload_form_values(request, "mime_types", "mime_type")
    chunk_output_path = _get_archiveresult_upload_form_value(request, "chunk_output_path")

    output_files = dict(existing_output_files or {})
    if not files:
        return output_files

    snapshot_dir = snapshot.output_dir
    plugin_dir = snapshot_dir / plugin_name
    storage = FileSystemStorage(location=str(plugin_dir))

    if chunk_output_path:
        if len(files) != 1:
            raise HttpError(400, "Exactly one ArchiveResult file chunk is required")

        uploaded_file = files[0]
        relative_output_path = _normalize_uploaded_archiveresult_output_path(
            chunk_output_path,
            filename=uploaded_file.name,
        )
        chunk_index = _parse_archiveresult_upload_int(
            _get_archiveresult_upload_form_value(request, "chunk_index"),
            "chunk_index",
        )
        chunk_count = _parse_archiveresult_upload_int(
            _get_archiveresult_upload_form_value(request, "chunk_count"),
            "chunk_count",
        )
        chunk_offset = _parse_archiveresult_upload_int(
            _get_archiveresult_upload_form_value(request, "chunk_offset"),
            "chunk_offset",
        )
        chunk_total_size = _parse_archiveresult_upload_int(
            _get_archiveresult_upload_form_value(request, "chunk_total_size"),
            "chunk_total_size",
        )

        if chunk_count < 1:
            raise HttpError(400, "ArchiveResult chunk_count must be at least 1")
        if chunk_index >= chunk_count:
            raise HttpError(400, "ArchiveResult chunk_index must be less than chunk_count")
        if chunk_total_size and chunk_offset > chunk_total_size:
            raise HttpError(400, "ArchiveResult chunk_offset cannot exceed chunk_total_size")

        if chunk_index == 0 and chunk_offset == 0 and storage.exists(relative_output_path):
            storage.delete(relative_output_path)

        current_size = storage.size(relative_output_path) if storage.exists(relative_output_path) else 0
        if current_size != chunk_offset:
            raise HttpError(
                409,
                f"ArchiveResult chunk offset mismatch for {relative_output_path}: expected {current_size}, got {chunk_offset}",
            )

        Path(storage.path(relative_output_path)).parent.mkdir(parents=True, exist_ok=True)
        with storage.open(relative_output_path, "ab") as destination:
            for chunk in uploaded_file.chunks():
                destination.write(chunk)

        size = storage.size(relative_output_path)
        upload_complete = chunk_index + 1 == chunk_count
        if upload_complete and size != chunk_total_size:
            raise HttpError(
                409,
                f"ArchiveResult chunk size mismatch for {relative_output_path}: expected {chunk_total_size}, got {size}",
            )

        guessed_mime = mimetypes.guess_type(relative_output_path)[0]
        output_mime_type = (mime_types[0] if mime_types else "") or uploaded_file.content_type or guessed_mime or "application/octet-stream"
        output_files[relative_output_path] = {
            "extension": PurePosixPath(relative_output_path).suffix.lower().lstrip("."),
            "mimetype": output_mime_type,
            "size": size,
            "upload": {
                "chunked": True,
                "chunk_index": chunk_index,
                "chunk_count": chunk_count,
                "chunks_received": chunk_index + 1,
                "complete": upload_complete,
            },
        }

        return output_files

    for index, uploaded_file in enumerate(files):
        relative_output_path = _normalize_uploaded_archiveresult_output_path(
            output_paths[index] if index < len(output_paths) else "",
            filename=uploaded_file.name,
        )
        if storage.exists(relative_output_path):
            storage.delete(relative_output_path)
        saved_output_path = storage.save(relative_output_path, uploaded_file)
        size = storage.size(saved_output_path)
        guessed_mime = mimetypes.guess_type(saved_output_path)[0]
        output_mime_type = (
            (mime_types[index] if index < len(mime_types) else "")
            or uploaded_file.content_type
            or guessed_mime
            or "application/octet-stream"
        )
        output_files[saved_output_path] = {
            "extension": PurePosixPath(saved_output_path).suffix.lower().lstrip("."),
            "mimetype": output_mime_type,
            "size": size,
        }

    return output_files


@router.post(
    "/archiveresults",
    response=ArchiveResultSchema,
    url_name="create_archiveresult",
)
def create_archiveresult(
    request: HttpRequest,
    snapshot_id: Form[str],
    plugin: Form[str],
    output_str: Form[str] = "",
    hook_name: Form[str] = ARCHIVERESULT_UPLOAD_HOOK_NAME,
    status: Form[str] = str(ArchiveResult.StatusChoices.SUCCEEDED),
    output_json: Form[str] = "",
):
    """Create or update an ArchiveResult with one or more output files."""
    snapshot = _get_snapshot_by_ref(snapshot_id)
    plugin_name = _normalize_uploaded_archiveresult_plugin(plugin)
    normalized_status = ArchiveResult.normalize_status(status)
    parsed_output_json = _parse_archiveresult_output_json(output_json)
    hook = hook_name or ARCHIVERESULT_UPLOAD_HOOK_NAME
    result_lookup = {
        "snapshot": snapshot,
        "plugin": plugin_name,
        "hook_name": hook,
    }
    uploaded_output_files = _write_archiveresult_files(
        request,
        snapshot,
        plugin_name,
        allow_empty=True,
    )
    result = ArchiveResult.objects.filter(**result_lookup).first()
    for _attempt in range(3):
        output_files = {
            **(result.output_file_map() if result else {}),
            **uploaded_output_files,
        }
        output_size, output_mimetypes = _summarize_archiveresult_output_files(output_files)
        output_file_paths = list(output_files.keys())
        result_status = normalized_status
        if result and result_status == ArchiveResult.StatusChoices.STARTED and result.status != ArchiveResult.StatusChoices.STARTED:
            result_status = result.status
        now = timezone.now()
        values = {
            "status": result_status,
            "output_str": output_str or (output_file_paths[0] if output_file_paths else ""),
            "output_json": parsed_output_json,
            "output_files": output_files,
            "output_size": output_size,
            "output_mimetypes": output_mimetypes,
            "start_ts": result.start_ts or now if result else now,
            "end_ts": now,
        }
        if result:
            if result.safe_update(values):
                break
            continue
        result, created = ArchiveResult.get_or_create_by_hook(
            snapshot,
            plugin_name,
            hook,
            defaults=values,
        )
        if created:
            break
    else:
        raise HttpError(409, "ArchiveResult changed while upload metadata was being updated")

    if result.status != ArchiveResult.StatusChoices.STARTED:
        _queue_archiveresult_snapshot_maintenance(snapshot)
    return result


@router.patch("/archiveresult/{archiveresult_id}", response=ArchiveResultSchema, url_name="patch_archiveresult")
def patch_archiveresult(
    request: HttpRequest,
    archiveresult_id: str,
):
    """Append or replace files on an existing ArchiveResult."""
    result = ArchiveResult.objects.select_related("snapshot__crawl__created_by").get(_uuid_ref_query("id", archiveresult_id))
    uploaded_output_files = _write_archiveresult_files(
        request,
        result.snapshot,
        result.plugin,
    )
    output_str = _get_archiveresult_upload_form_value(request, "output_str")
    status = _get_archiveresult_upload_form_value(request, "status")
    output_json = _get_archiveresult_upload_form_value(request, "output_json")
    parsed_output_json = _parse_archiveresult_output_json(output_json) if output_json else None

    if not ArchiveResult.output_files_upload_complete(uploaded_output_files):
        result.output_files = {**result.output_file_map(), **uploaded_output_files}
        result.output_size, result.output_mimetypes = _summarize_archiveresult_output_files(result.output_files)
        return result

    for _attempt in range(3):
        output_files = {**result.output_file_map(), **uploaded_output_files}
        output_size, output_mimetypes = _summarize_archiveresult_output_files(output_files)
        values: dict[str, Any] = {
            "output_files": output_files,
            "output_size": output_size,
            "output_mimetypes": output_mimetypes,
            "end_ts": timezone.now(),
        }
        if output_str:
            values["output_str"] = output_str
        if status:
            normalized_status = ArchiveResult.normalize_status(status)
            if normalized_status == ArchiveResult.StatusChoices.STARTED and result.status != ArchiveResult.StatusChoices.STARTED:
                normalized_status = result.status
            values["status"] = normalized_status
        elif result.status == ArchiveResult.StatusChoices.QUEUED:
            values["status"] = ArchiveResult.StatusChoices.SUCCEEDED
        if output_json:
            values["output_json"] = parsed_output_json
        if result.safe_update(values):
            break
    else:
        raise HttpError(409, "ArchiveResult changed while upload metadata was being updated")

    if result.status != ArchiveResult.StatusChoices.STARTED:
        _queue_archiveresult_snapshot_maintenance(result.snapshot)

    return result


### Snapshot #########################################################################


class SnapshotSchema(Schema):
    TYPE: str = "core.models.Snapshot"
    id: UUID
    crawl_id: UUID
    folder_id: UUID | None
    folder_name: str | None = None
    persona_id: UUID | None = None
    persona_name: str | None = None
    persona: str | None
    created_by_id: str
    created_by_username: str
    created_at: datetime
    modified_at: datetime
    status: str
    retry_at: datetime | None
    bookmarked_at: datetime
    downloaded_at: datetime | None
    url: str
    tags: list[str]
    title: str | None
    timestamp: str
    archive_path: str
    replay_url: str = ""
    archive_size: int
    output_size: int
    num_archiveresults: int
    archiveresults: list[MinimalArchiveResultSchema]

    permissions: str = ""
    thumbnail_url: str = ""

    @model_serializer(mode="wrap")
    def serialize_access(self, handler, info):
        result = handler(self)
        request = (info.context or {}).get("request")
        if request is None or not hasattr(request, "_shared_snapshots"):
            return result
        # A shared search result must not expose the owner's account, persona,
        # filesystem paths, tags or unrelated folder names.
        return {key: result[key] for key in ("id", "url", "title", "permissions", "created_at", "replay_url", "thumbnail_url")}

    @field_serializer("id", "crawl_id", "folder_id", "persona_id")
    def compact_ids(self, value: UUID | None) -> str | None:
        # WHY: Pydantic reparses record strings as ordinary UUIDs; the API's
        # persisted identifiers use CompactUUID's compact spelling.
        return value.hex if value is not None else None

    @model_validator(mode="wrap")
    @classmethod
    def serialize_snapshot(cls, value, handler, info):
        if isinstance(value, Snapshot):
            # WHY: REST and exports must resolve metadata from the same saved
            # capture, including its original owner after a deduplicated submission.
            request = (info.context or {}).get("request")
            restricted = getattr(getattr(request, "_api_token", None), "restricted", False)
            record = value.serialize_record(value, [tag.name for tag in value.tags.all()])
            if restricted and request is not None and value.folder_id:
                if not hasattr(request, "_visible_folder_ids"):
                    request._visible_folder_ids = {folder.pk for folder in Folder.tree(public=True, request=request)}
                if value.folder_id not in request._visible_folder_ids:
                    record["folder_id"] = record["folder_name"] = None
            if request is not None and hasattr(request, "_shared_snapshots"):
                from archivebox.core.views import snapshot_token_replay_url

                record["thumbnail_url"] = snapshot_token_replay_url(request, value, thumbnail=True)
                if value.permissions == "private":
                    record["replay_url"] = snapshot_token_replay_url(request, value)
            include_results = request is not None and request.__dict__.get("with_archiveresults", False)
            results = []
            if include_results:
                results = value.archiveresult_set.all()
                # Keep the list endpoint's page prefetch; applying select_related
                # again clones its cached QuerySet and repeats one read per item.
                if "archiveresult_set" not in getattr(value, "_prefetched_objects_cache", {}):
                    results = _with_archiveresult_processes(results, nested=True)
                # Serialization needs every row anyway. Use the same read for
                # both fields so a concurrent capture cannot skew the total.
                result_count = len(results)
            else:
                result_count = getattr(value, "num_archiveresults", None)
                if result_count is None:
                    result_count = value.archiveresult_set.count()
            value = {
                **record,
                # Keep REST's existing persona spelling and string owner IDs.
                "persona": record["persona_name"],
                "created_by_id": str(record["created_by_id"]),
                "retry_at": value.retry_at,
                "archive_path": value.archive_path_from_db,
                "permissions": value.permissions,
                "replay_url": record.get("replay_url")
                or (get_snapshot_base_url(str(value.id), request=request) if request is not None else ""),
                # This reverse FK contains each result once; DISTINCT would
                # materialize wide JSON columns just to count indexed rows.
                "num_archiveresults": result_count,
                "archiveresults": results,
            }
        return handler(value)


class SnapshotUpdateSchema(Schema):
    folder_id: UUID | None = None
    action: str | None = None
    status: str | None = None
    retry_at: datetime | None = None
    tags: list[str] | None = None


class SnapshotCreateSchema(Schema):
    folder_id: UUID | None = None
    url: str
    crawl_id: str | None = None
    depth: int = 0
    title: str | None = None
    tags: list[str] | None = None
    status: str | None = None


class SnapshotDeleteResponseSchema(Schema):
    success: bool
    snapshot_id: str
    crawl_id: str
    deleted_count: int
    queued_count: int


def normalize_tag_list(tags: list[str] | None = None) -> list[str]:
    return [tag.strip() for tag in (tags or []) if tag and tag.strip()]


class _SpooledSnapshotRssFeed(Rss201rev2Feed):
    """Keep one Django-generated item in memory while tracking the channel date."""

    def __init__(self, output, items, **kwargs):
        super().__init__(**kwargs)
        self.output = output
        self.item_file = items
        self.item_xml = SimplerXMLGenerator(items, "utf-8", short_empty_elements=True)
        self.latest_date = None

    def add_item(self, *args, **kwargs):
        super().add_item(*args, **kwargs)
        for key in ("updateddate", "pubdate"):
            date = self.items[0].get(key)
            if date and (self.latest_date is None or date > self.latest_date):
                self.latest_date = date
        super().write_items(self.item_xml)
        self.items.clear()

    def latest_post_date(self):
        return self.latest_date or super().latest_post_date()

    def write_items(self, handler):
        # The root elements have been written to the same UTF-8 text output;
        # these are already escaped Django item fragments, not raw input.
        self.item_file.seek(0)
        copyfileobj(self.item_file, self.output, length=64 * 1024)


def _snapshots_rss_feed(request, *, snapshots, title, feed_factory: Callable[..., Rss201rev2Feed] = Rss201rev2Feed):
    config = get_request_config(request)
    # A feed can outlive the LAN or tailnet used to download it. Keep both
    # its self link and every archived item on the canonical server.
    web_base_url = build_web_url("/", request=None if config.BASE_URL else request, config=config).rstrip("/")
    from archivebox.core.exports import CREDENTIAL_PARAMETERS

    feed_query = request.GET.copy()
    for key in list(feed_query):
        if key.lower() in CREDENTIAL_PARAMETERS:
            feed_query.pop(key)
    feed_path = request.path
    feed_url = request.build_absolute_uri(f"{feed_path}?{feed_query.urlencode()}" if feed_query else feed_path)
    if "," in config.BASE_URL:
        base_url = get_admin_base_url(config=config) if feed_path.startswith("/admin/") else get_api_base_url(config=config)
        feed_url = base_url + feed_path + (f"?{feed_query.urlencode()}" if feed_query else "")

    feed = feed_factory(
        title=title,
        link=f"{web_base_url}/public/",
        description="Recently added ArchiveBox snapshots.",
        language="en",
        feed_url=feed_url,
    )

    for snapshot in snapshots:
        # Every item shares this request's web origin. Rebuilding it for each
        # snapshot repeats config/host parsing throughout large RSS exports.
        archived_url = web_base_url + build_snapshot_detail_path(snapshot.archive_path_from_db)
        rss_tags = getattr(snapshot, "_rss_export_tags", None)
        tags = [tag.name for tag in (snapshot.tags.all() if rss_tags is None else rss_tags)]
        crawl_user = snapshot.crawl.created_by if snapshot.crawl_id else None
        description = f"Original URL: {snapshot.url}\nArchived snapshot: {archived_url}"
        feed.add_item(
            title=unescape(snapshot.title or snapshot.url),
            link=archived_url or web_base_url,
            description=description,
            unique_id=str(snapshot.id),
            unique_id_is_permalink=False,
            pubdate=snapshot.bookmarked_at or snapshot.created_at,
            updateddate=snapshot.modified_at,
            author_name=crawl_user.username if crawl_user else None,
            categories=tags,
        )

    return feed


def _snapshots_rss_response(request: HttpRequest, *, snapshots, title: str = "ArchiveBox Snapshots") -> HttpResponse:
    feed = _snapshots_rss_feed(request, snapshots=snapshots, title=title)
    return HttpResponse(feed.writeString("utf-8"), content_type="application/rss+xml; charset=utf-8")


def _write_spooled_snapshots_rss(request, *, snapshots, output):
    with TemporaryFile(mode="w+", encoding="utf-8", newline="") as items:
        feed = _snapshots_rss_feed(
            request,
            snapshots=snapshots,
            title="ArchiveBox Snapshots",
            feed_factory=partial(_SpooledSnapshotRssFeed, output, items),
        )
        feed.write(output, "utf-8")


class SnapshotFilterSchema(FilterSchema):
    folder_id: UUID | None = None

    def filter_folder_id(self, value):
        # Folder visibility depends on the caller, so resolve it in get_snapshots.
        return Q()

    domain: str | None = None
    crawl_id: Annotated[UUID | None, FilterLookup("crawl_id")] = None
    id: Annotated[str | None, FilterLookup(["id__istartswith", "id__iendswith", "timestamp__startswith"])] = None
    created_by_id: Annotated[str | None, FilterLookup("crawl__created_by_id")] = None
    created_by_username: Annotated[str | None, FilterLookup("crawl__created_by__username__icontains")] = None
    created_at__gte: Annotated[datetime | None, FilterLookup("created_at__gte")] = None
    created_at__lt: Annotated[datetime | None, FilterLookup("created_at__lt")] = None
    created_at: Annotated[datetime | None, FilterLookup("created_at")] = None
    modified_at: Annotated[datetime | None, FilterLookup("modified_at")] = None
    modified_at__gte: Annotated[datetime | None, FilterLookup("modified_at__gte")] = None
    modified_at__lt: Annotated[datetime | None, FilterLookup("modified_at__lt")] = None
    search: str | None = None
    search_mode: str | None = None
    status: str | None = None
    url: Annotated[str | None, FilterLookup("url")] = None
    tag: Annotated[str | None, FilterLookup("tags__name")] = None
    title: Annotated[str | None, FilterLookup("title__icontains")] = None
    timestamp: Annotated[str | None, FilterLookup("timestamp__startswith")] = None
    bookmarked_at__gte: Annotated[datetime | None, FilterLookup("bookmarked_at__gte")] = None
    bookmarked_at__lt: Annotated[datetime | None, FilterLookup("bookmarked_at__lt")] = None

    def filter_search(self, value: str | None) -> Q:
        return Q()

    def filter_domain(self, value: str | None) -> Q:
        return Q()

    def filter_search_mode(self, value: str | None) -> Q:
        return Q()

    def filter_status(self, value: str | None) -> Q:
        return Q()


@router.get("/snapshots", response=list[SnapshotSchema], url_name="get_snapshots", auth=snapshot_token_auth)
@paginate(CustomPagination)
def get_snapshots(request: HttpRequest, response: HttpResponse, filters: Query[SnapshotFilterSchema], with_archiveresults: bool = False):
    """List all Snapshot entries matching these filters."""
    # Clients can select exact-ID batching without guessing a server version.
    response["X-ArchiveBox-Snapshot-ID-Query"] = "id__in"
    if getattr(request, "_api_token").restricted:
        with_archiveresults = False
    setattr(request, "with_archiveresults", with_archiveresults)
    from archivebox.search.query import apply_snapshot_filters

    try:
        queryset = apply_snapshot_filters(
            # Sync polls need the exported metadata and retry date. Reading
            # crawl inputs, folder rules and persona configs dwarfs that data.
            Snapshot.objects.select_related("crawl__created_by", "crawl__persona", "folder").only(
                *Snapshot.SERIALIZED_FIELDS.values(),
                "permissions",
                "retry_at",
            ),
            domain=filters.domain,
            status=filters.status,
        )
    except ValueError as err:
        raise HttpError(400, str(err)) from err
    if (shared := getattr(request, "_shared_snapshots", None)) is not None:
        # Always intersect the live share before searching, counting or paging.
        queryset = queryset.filter(pk__in=shared.values("pk"))
        response["Cache-Control"] = "private, no-store"
    elif getattr(request, "_api_token").restricted:
        queryset = queryset.filter(personal_snapshots(request.user))
    if filters.folder_id is not None:
        if shared is not None:
            raise HttpError(404, "Folder not found")
        # Compile rule references from the same visible folder tree used
        # to serialize metadata. Restricted keys still only read owned rows.
        folders = None
        if getattr(request, "_api_token").restricted:
            folders = Folder.tree(public=True, request=request)
            visible = {folder.pk for folder in folders}
            setattr(request, "_visible_folder_ids", visible)
            if filters.folder_id not in visible:
                raise HttpError(404, "Folder not found")
        else:
            get_object_or_404(Folder, pk=filters.folder_id)
        matches = cast(SnapshotQuerySet, queryset).in_folder(filters.folder_id, folders=folders)
        queryset = queryset.filter(pk__in=matches.values("pk"))
    # Prefetch only the paginated snapshots. Without this, serialization reads
    # tags and result counts once per item on every client metadata poll.
    queryset = queryset.prefetch_related("tags")
    if with_archiveresults:
        queryset = queryset.prefetch_related(
            Prefetch("archiveresult_set", queryset=_with_archiveresult_processes(ArchiveResult.objects.all(), nested=True)),
        )
    else:
        # Use the existing indexed scalar count, rather than loading result
        # manifests or grouping the entire filtered snapshot collection.
        queryset = queryset.annotate(num_archiveresults=ArchiveResult.snapshot_count_expr())
    queryset = filters.filter(queryset)
    query = (filters.search or "").strip()
    # Only tag joins and search can fan out here. DISTINCT on a status/date
    # poll otherwise builds a temporary tree for the count and every skipped
    # row, including the result-count subquery, before reaching the page.
    if filters.tag is not None or query:
        queryset = queryset.distinct()
    if not query:
        return queryset

    runtime_config = getattr(request, "archivebox_config")
    search_mode = get_search_mode(filters.search_mode or "query", config=runtime_config)
    try:
        matches = apply_snapshot_search(
            queryset,
            query,
            search_mode=search_mode,
            config=runtime_config,
            public=getattr(request, "_api_token").restricted,
            include_id_matches=True,
        )
        if getattr(matches, "search_partial", False):
            response["X-ArchiveBox-Search-Partial"] = "1"
        return matches
    except (ValueError, ValidationError) as err:
        raise HttpError(400, str(err)) from err
    except Exception:
        if search_mode == "query":
            raise
        if get_search_mode_backend(search_mode, config=runtime_config):
            return queryset.none()
        return apply_snapshot_search(
            queryset,
            query,
            search_mode="meta",
            config=runtime_config,
            include_id_matches=True,
            public=getattr(request, "_api_token").restricted,
        )


@router.get("/snapshot/{snapshot_id}/peer/screencast.jpg", auth=None, url_name="peer_screencast")
def peer_screencast(request: HttpRequest, snapshot_id: UUID, after: float):
    """Authorize the full snapshot ID here before asking its runner for a live JPEG."""
    from archivebox.core.permissions import can_view_snapshot
    from archivebox.misc.db import is_postgres
    from archivebox.progressmonitor.frames import request_frame

    authenticated_user_from_request(request)
    snapshot = Snapshot.objects.only("permissions", "crawl_id").filter(pk=snapshot_id, status=Snapshot.StatusChoices.STARTED).first()
    if not is_postgres() or not snapshot or not can_view_snapshot(request, snapshot) or not math.isfinite(after):
        raise HttpError(404, "Snapshot not found")
    frame = request_frame(snapshot.crawl_id, snapshot.pk, after)
    if not frame:
        raise HttpError(404, "No frame for this capture yet")
    return HttpResponse(
        frame,
        content_type="image/jpeg",
        headers={"Cache-Control": "no-store, no-cache, max-age=0, must-revalidate", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/snapshot/{snapshot_id}", response=SnapshotSchema, url_name="get_snapshot", auth=snapshot_token_auth)
def get_snapshot(request: HttpRequest, snapshot_id: str, with_archiveresults: bool = True):
    """Get a specific Snapshot by id."""
    setattr(request, "with_archiveresults", with_archiveresults)
    if getattr(request, "_api_token").restricted:
        setattr(request, "with_archiveresults", False)
        if (shared := getattr(request, "_shared_snapshots", None)) is not None:
            try:
                return get_object_or_404(shared, pk=UUID(snapshot_id))
            except ValueError as err:
                raise HttpError(404, "Snapshot not found") from err
        return _get_snapshot_by_ref(snapshot_id, owner=request.user)
    return _get_snapshot_by_ref(snapshot_id)


@router.post("/snapshots", response=SnapshotSchema, url_name="create_snapshot", auth=snapshot_token_auth)
def create_snapshot(request: HttpRequest, data: SnapshotCreateSchema):
    tags = normalize_tag_list(data.tags)
    try:
        status = normalize_snapshot_status(data.status)
    except ValueError as err:
        raise HttpError(400, str(err)) from err
    if not data.url.strip():
        raise HttpError(400, "URL is required")
    try:
        validate_url_length(data.url.strip())
    except ValueError as err:
        raise HttpError(400, str(err)) from err
    if data.depth not in (0, 1, 2, 3, 4):
        raise HttpError(400, "depth must be between 0 and 4")

    crawl_options = {}
    if getattr(request, "_api_token").restricted:
        from archivebox.personas.models import Persona
        from archivebox.misc.util import validate_url

        if data.crawl_id or data.folder_id or data.status or data.tags or data.depth:
            raise HttpError(403, "Submit a URL and optional title")
        try:
            data.url = validate_url(data.url)
            persona = Persona.find_named(getattr(request, "archivebox_config").ANONYMOUS_PERSONA)
        except (ValidationError, ValueError) as err:
            raise HttpError(400, "Invalid URL or Persona") from err
        if not persona or persona.permissions != "public":
            raise HttpError(403, "Public Persona required")
        # Create an independent Crawl. A collection-wide ONLY_NEW match
        # must never return another user's capture to the submitting key.
        crawl_options = {"persona": persona, "config": {"ONLY_NEW": False}}

    if data.folder_id is not None:
        folder = get_object_or_404(Folder, pk=data.folder_id)
        if folder.is_smart and not folder.is_container:
            raise HttpError(400, "Choose a regular folder as the destination.")
        data.folder_id = folder.pk
    if data.crawl_id:
        crawl = get_crawl_by_ref(data.crawl_id)
    else:
        crawl = Crawl.objects.create(
            urls=data.url,
            folder_id=data.folder_id,
            max_depth=max(data.depth, 0),
            **crawl_options,
            tags_str=",".join(tags),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=timezone.now(),
            created_by=request.user if isinstance(request.user, User) else None,
        )

    # Browser uploads must not wait behind the runner's crawl-wide lifecycle
    # lock. The unique insert recovery and CAS update below are the request-side
    # coordination boundary for this idempotent metadata sync.
    # /über and /%C3%BCber are one URL; match a snapshot stored in either.
    snapshot = Snapshot.objects.filter(url__in=equivalent_urls(data.url), crawl=crawl).first()
    if snapshot is None and bool(crawl.get_current_config().get("ONLY_NEW", True)):
        # Uploading browser metadata is part of the same submission as /add.
        # It must honor the runner's deduplication policy, even if it arrives
        # before the runner has processed that crawl. Report the actual owner
        # so clients never mistake a reused capture for one they just created.
        snapshot = (
            Snapshot.objects.filter(url__in=equivalent_urls(data.url))
            .exclude(status=Snapshot.DELETING_STATE)
            .order_by("-created_at")
            .first()
        )
        if snapshot is not None:
            setattr(request, "with_archiveresults", False)
            return snapshot
    if snapshot is None:
        try:
            snapshot = Snapshot(
                url=data.url,
                crawl=crawl,
                folder_id=data.folder_id,
                depth=data.depth,
                title=data.title,
                timestamp=str(timezone.now().timestamp()),
                status=status or Snapshot.StatusChoices.QUEUED,
                retry_at=timezone.now(),
            )
            # Explicit browser metadata owns its tags. Otherwise Snapshot.save
            # reads the live crawl defaults in write order; never apply an older
            # copy of those defaults as if the browser had supplied them.
            snapshot.save(force_insert=True, inherit_crawl_tags=not (data.crawl_id and tags))
        except IntegrityError:
            snapshot = Snapshot.objects.filter(url=data.url, crawl=crawl).first()
            if snapshot is None:
                raise

    for _attempt in range(3):
        updates: dict[str, Any] = {}
        if data.title is not None and snapshot.title != data.title:
            updates["title"] = data.title
        if status is not None and snapshot.status != status:
            updates["status"] = status
        if not updates or snapshot.safe_update(updates, extra_filter={"modified_at": snapshot.modified_at}):
            break
    else:
        raise HttpError(409, "Snapshot changed while metadata was being updated")

    if tags:
        snapshot.save_tags(
            tags,
            created_by=request.user if isinstance(request.user, User) else None,
        )

    setattr(request, "with_archiveresults", False)
    return snapshot


@router.patch("/snapshot/{snapshot_id}", response=SnapshotSchema, url_name="patch_snapshot", auth=snapshot_token_auth)
def patch_snapshot(request: HttpRequest, snapshot_id: str, data: SnapshotUpdateSchema):
    """Update snapshot metadata or scheduling.

    The legacy resume/unpause actions queue a full capture restart; they do not
    continue an interrupted attempt from its previous hook results.
    """
    if getattr(request, "_api_token").restricted and (data.model_fields_set != {"action"} or not data.action):
        raise HttpError(403, "Choose pause, resume or cancel")
    snapshot = _get_snapshot_by_ref(snapshot_id, owner=request.user if getattr(request, "_api_token").restricted else None)
    crawl_id = str(snapshot.crawl_id)

    payload = data.dict(exclude_unset=True)
    update_fields = ["modified_at"]
    action = payload.pop("action", None)
    tags = payload.pop("tags", None)

    if action:
        if action == "pause":
            apply_explicit_status(snapshot, Snapshot.StatusChoices.PAUSED)
        elif action in ("resume", "unpause"):
            # Resume only wakes paused work. An explicit queued status can
            # also request another attempt at a previously completed URL.
            snapshot.resume()
        elif action == "cancel":
            apply_explicit_status(snapshot, Snapshot.StatusChoices.SEALED)
        else:
            raise HttpError(400, f"Invalid action: {action}")
        setattr(request, "with_archiveresults", False)
        return snapshot

    if tags is not None and not payload:
        # A runner can hold the crawl lock for the entire capture. Tags are
        # metadata only; reserve the database writer before reading memberships
        # so concurrent replacements serialize without a SQLite read upgrade.
        names = normalize_tag_list(tags)
        with transaction.atomic():
            if not snapshot.safe_update({}, refresh=False):
                raise HttpError(404, "Snapshot not found")
            snapshot = _get_snapshot_by_ref(str(snapshot.pk))
            snapshot.save_tags(names, created_by=request.user if isinstance(request.user, User) else None)
        setattr(request, "with_archiveresults", False)
        return snapshot

    with crawl_lifecycle_lock(crawl_id):
        snapshot = _get_snapshot_by_ref(snapshot_id)
        if "status" in payload:
            try:
                payload["status"] = normalize_snapshot_status(payload["status"])
            except ValueError as err:
                raise HttpError(400, str(err)) from err

        if "folder_id" in payload:
            if payload["folder_id"] is not None:
                get_object_or_404(Folder, pk=payload["folder_id"])
            try:
                Folder.move_snapshots(Snapshot.objects.filter(pk=snapshot.pk), payload["folder_id"])
            except ValidationError as error:
                raise HttpError(400, " ".join(error.messages)) from error
            snapshot.refresh_from_db()

        if tags is not None:
            snapshot.save_tags(
                normalize_tag_list(tags),
                created_by=request.user if isinstance(request.user, User) else None,
            )

        if payload.get("status") == Snapshot.StatusChoices.SEALED:
            # Cancellation needs the persisted status and lease: assigning the
            # requested values first skips sealing or loses its ownership CAS.
            apply_explicit_status(snapshot, payload["status"])
        else:
            if "status" in payload:
                snapshot.status = payload["status"]
                update_fields.append("status")
            if "retry_at" in payload:
                snapshot.retry_at = payload["retry_at"]
                update_fields.append("retry_at")
            snapshot.save(update_fields=update_fields)
    setattr(request, "with_archiveresults", False)
    return snapshot


@router.delete("/snapshot/{snapshot_id}", response=SnapshotDeleteResponseSchema, url_name="delete_snapshot", auth=snapshot_token_auth)
def delete_snapshot(request: HttpRequest, snapshot_id: str):
    """Queue deletion; the normal server runner stops writers and removes files.

    The snapshot remains readable with status=deleting until cleanup succeeds.
    queued_count reports acceptance; deleted_count is zero in this response.
    """
    snapshot = get_snapshot(request, snapshot_id, with_archiveresults=False)
    snapshot_id_str = str(snapshot.id)
    crawl_id_str = str(snapshot.crawl_id)
    # Use the same durable queue as the admin delete action. Stopping writers
    # and removing archive files belongs to the runner, never the HTTP request.
    selected = Snapshot.objects.filter(pk=snapshot.pk)
    if getattr(request, "_api_token").restricted:
        selected = selected.filter(personal_snapshots(request.user))
    queued_count = selected.request_delete()
    return {
        "success": True,
        "snapshot_id": snapshot_id_str,
        "crawl_id": crawl_id_str,
        "deleted_count": 0,
        "queued_count": queued_count,
    }


### Tag #########################################################################


class TagSchema(Schema):
    TYPE: str = "core.models.Tag"
    id: int
    modified_at: datetime
    created_at: datetime
    created_by_id: str
    created_by_username: str
    name: str
    num_snapshots: int
    snapshots: list[SnapshotSchema]

    @staticmethod
    def resolve_created_by_id(obj):
        return str(obj.created_by_id)

    @staticmethod
    def resolve_created_by_username(obj):
        user_model = get_user_model()
        user = user_model.objects.get(id=obj.created_by_id)
        username = user.get_username()
        return username if isinstance(username, str) else str(user)

    @staticmethod
    def resolve_num_snapshots(obj, context):
        return obj.snapshot_set.all().distinct().count()

    @staticmethod
    def resolve_snapshots(obj, context):
        if bool(context["request"].__dict__.get("with_snapshots", False)):
            return obj.snapshot_set.all().distinct()
        return Snapshot.objects.none()


@router.get("/tags", response=list[TagSchema], url_name="get_tags")
@paginate(CustomPagination)
def get_tags(request: HttpRequest):
    setattr(request, "with_snapshots", False)
    setattr(request, "with_archiveresults", False)
    return get_matching_tags()


@router.get("/tag/{tag_id}", response=TagSchema, url_name="get_tag")
def get_tag(request: HttpRequest, tag_id: str, with_snapshots: bool = True):
    setattr(request, "with_snapshots", with_snapshots)
    setattr(request, "with_archiveresults", False)
    try:
        return get_tag_by_ref(tag_id)
    except (Tag.DoesNotExist, ValidationError):
        raise HttpError(404, "Tag not found")


@router.get(
    "/any/{id}",
    response=Union[SnapshotSchema, ArchiveResultSchema, TagSchema, CrawlSchema],
    url_name="get_any",
    summary="Get any object by its ID",
)
def get_any(request: HttpRequest, id: str):
    """Get any object by its ID (e.g. snapshot, archiveresult, tag, crawl, etc.)."""
    setattr(request, "with_snapshots", False)
    setattr(request, "with_archiveresults", False)

    from archivebox.api.v1_crawls import get_crawl

    for getter in [get_snapshot, get_archiveresult, get_tag, get_crawl]:
        try:
            response = getter(request, id)
        except (ObjectDoesNotExist, MultipleObjectsReturned):
            # A partial reference may miss or be ambiguous for one model but
            # uniquely identify another. Operational failures are not misses.
            continue
        except HttpError as error:
            if error.status_code != 404:
                raise
            continue
        if isinstance(response, Model):
            return redirect(
                f"/api/v1/{response._meta.app_label}/{response._meta.model_name}/{response.pk}?{request.META['QUERY_STRING']}",
            )

    raise HttpError(404, "Object with given ID not found")


### Tag Editor API Endpoints #########################################################################


class TagAutocompleteSchema(Schema):
    tags: list[dict]


class TagCreateSchema(Schema):
    name: str


class TagCreateResponseSchema(Schema):
    success: bool
    tag_id: int
    tag_name: str
    created: bool


class TagSearchSnapshotSchema(Schema):
    id: str
    title: str
    url: str
    favicon_url: str
    admin_url: str
    archive_url: str
    downloaded_at: str | None = None


class TagSearchCardSchema(Schema):
    id: int
    name: str
    slug: str
    num_snapshots: int
    filter_url: str
    edit_url: str
    export_urls_url: str
    export_jsonl_url: str
    rename_url: str
    delete_url: str
    snapshots: list[TagSearchSnapshotSchema]


class TagSearchResponseSchema(Schema):
    tags: list[TagSearchCardSchema]
    sort: str
    created_by: str
    year: str
    has_snapshots: str


class TagUpdateSchema(Schema):
    name: str


class TagUpdateResponseSchema(Schema):
    success: bool
    tag_id: int
    tag_name: str


class TagDeleteResponseSchema(Schema):
    success: bool
    tag_id: int
    deleted_count: int


class TagSnapshotRequestSchema(Schema):
    snapshot_id: str
    tag_name: str | None = None
    tag_id: int | None = None


class TagSnapshotResponseSchema(Schema):
    success: bool
    tag_id: int
    tag_name: str


def _get_snapshot_for_tag_edit(snapshot_ref: str) -> Snapshot:
    snapshot_ref = str(snapshot_ref or "").strip().lower()
    if not snapshot_ref:
        raise HttpError(400, "Snapshot id is required")

    snapshot_qs = Snapshot.objects.only("id")
    is_full_uuid = len(snapshot_ref.replace("-", "")) == 32 and all(char in "0123456789abcdef-" for char in snapshot_ref)
    if is_full_uuid:
        try:
            return snapshot_qs.get(pk=snapshot_ref.replace("-", ""))
        except (Snapshot.DoesNotExist, ValueError):
            pass

    if len(snapshot_ref) >= 14:
        try:
            return snapshot_qs.get(timestamp=snapshot_ref)
        except Snapshot.DoesNotExist:
            pass
        except Snapshot.MultipleObjectsReturned:
            snapshot = snapshot_qs.filter(timestamp=snapshot_ref).first()
            if snapshot is not None:
                return snapshot

    try:
        return snapshot_qs.get(Q(id__startswith=snapshot_ref) | Q(timestamp__startswith=snapshot_ref))
    except Snapshot.DoesNotExist:
        raise HttpError(404, "Snapshot not found") from None
    except Snapshot.MultipleObjectsReturned:
        snapshot = snapshot_qs.filter(Q(id__startswith=snapshot_ref) | Q(timestamp__startswith=snapshot_ref)).first()
        if snapshot is None:
            raise HttpError(404, "Snapshot not found")
        return snapshot


@router.get("/tags/search/", response=TagSearchResponseSchema, url_name="search_tags")
def search_tags(
    request: HttpRequest,
    q: str = "",
    sort: str = "created_desc",
    created_by: str = "",
    year: str = "",
    has_snapshots: str = "all",
):
    """Return detailed tag cards for admin/live-search UIs."""
    normalized_sort = normalize_tag_sort(sort)
    normalized_created_by = normalize_created_by_filter(created_by)
    normalized_year = normalize_created_year_filter(year)
    normalized_has_snapshots = normalize_has_snapshots_filter(has_snapshots)
    return {
        "tags": build_tag_cards(
            query=q,
            request=request,
            preview_limit=0,
            sort=normalized_sort,
            created_by=normalized_created_by,
            year=normalized_year,
            has_snapshots=normalized_has_snapshots,
        ),
        "sort": normalized_sort,
        "created_by": normalized_created_by,
        "year": normalized_year,
        "has_snapshots": normalized_has_snapshots,
    }


@router.get("/tags/autocomplete/", response=TagAutocompleteSchema, url_name="tags_autocomplete", auth=None)
def tags_autocomplete(request: HttpRequest, q: str = ""):
    """Return tags matching the query for autocomplete."""
    authenticated_user_from_request(request)
    staff = is_admin_user(request)
    if not staff and not get_request_config(request).PUBLIC_INDEX:
        raise HttpError(401, "Authentication required")

    queryset = get_matching_tags(q).select_related(None).only("pk", "name")
    scope = None
    # A signed-in reader can browse their shares in the library. Public API
    # suggestions and counts must both stay on the published selection.
    if not staff or request.GET.get("public_only") == "1":
        scope = public_snapshots_queryset(Snapshot.objects.all())
    elif not cast(User, request.user).is_superuser:
        scope = discoverable_snapshots_queryset(request, Snapshot.objects.all())
    if scope is not None:
        # PostgreSQL otherwise hashes all visible tag assignments before
        # filtering the names. A typed search can join just matching tags.
        from django.db import connections

        if q and connections[queryset.db].vendor == "postgresql":
            queryset = queryset.filter(snapshot_set__in=scope.order_by()).distinct()
        else:
            queryset = queryset.filter(Exists(scope.filter(tags=OuterRef("pk"))))
    tags = list(queryset[: 50 if not q else 20])
    add_snapshot_counts(tags, snapshot_queryset=scope)

    return {
        "tags": [{"id": tag.pk, "name": tag.name, "num_snapshots": tag.__dict__.get("num_snapshots", 0)} for tag in tags],
    }


@router.post("/tags/create/", response=TagCreateResponseSchema, url_name="tags_create", auth=[*API_AUTH_METHODS, django_auth_is_staff])
def tags_create(request: HttpRequest, data: TagCreateSchema):
    """Create a new tag or return existing one."""
    if not cast(User, request.user).has_perm("core.add_tag"):
        raise HttpError(403, "Permission to add tags required")
    try:
        tag, created = get_or_create_tag(
            data.name,
            created_by=cast(User, request.user) if request.user.is_authenticated else None,
        )
    except ValueError as err:
        raise HttpError(400, str(err)) from err

    return {
        "success": True,
        "tag_id": tag.pk,
        "tag_name": tag.name,
        "created": created,
    }


@router.post("/tag/{tag_id}/rename", response=TagUpdateResponseSchema, url_name="rename_tag")
def rename_tag(request: HttpRequest, tag_id: int, data: TagUpdateSchema):
    try:
        tag = rename_tag_record(get_tag_by_ref(tag_id), data.name)
    except Tag.DoesNotExist as err:
        raise HttpError(404, "Tag not found") from err
    except ValueError as err:
        raise HttpError(400, str(err)) from err

    return {
        "success": True,
        "tag_id": tag.pk,
        "tag_name": tag.name,
    }


@router.delete("/tag/{tag_id}", response=TagDeleteResponseSchema, url_name="delete_tag")
def delete_tag(request: HttpRequest, tag_id: int):
    try:
        tag = get_tag_by_ref(tag_id)
    except Tag.DoesNotExist as err:
        raise HttpError(404, "Tag not found") from err

    deleted_count, _ = delete_tag_record(tag)
    return {
        "success": True,
        "tag_id": int(tag_id),
        "deleted_count": deleted_count,
    }


@router.post("/tags/add-to-snapshot/", response=TagSnapshotResponseSchema, url_name="tags_add_to_snapshot")
def tags_add_to_snapshot(request: HttpRequest, data: TagSnapshotRequestSchema):
    """Add a tag to a snapshot. Creates the tag if it doesn't exist."""
    snapshot = _get_snapshot_for_tag_edit(data.snapshot_id)

    # Get or create the tag
    if data.tag_name:
        try:
            tag, _ = get_or_create_tag(
                data.tag_name,
                created_by=cast(User, request.user) if request.user.is_authenticated else None,
            )
        except ValueError as err:
            raise HttpError(400, str(err)) from err
    elif data.tag_id:
        try:
            tag = get_tag_by_ref(data.tag_id)
        except Tag.DoesNotExist:
            raise HttpError(404, "Tag not found")
    else:
        raise HttpError(400, "Either tag_name or tag_id is required")

    snapshot.add_tag_ids([tag.pk])

    return {
        "success": True,
        "tag_id": tag.pk,
        "tag_name": tag.name,
    }


@router.post("/tags/remove-from-snapshot/", response=TagSnapshotResponseSchema, url_name="tags_remove_from_snapshot")
def tags_remove_from_snapshot(request: HttpRequest, data: TagSnapshotRequestSchema):
    """Remove a tag from a snapshot."""
    snapshot = _get_snapshot_for_tag_edit(data.snapshot_id)

    # Get the tag
    if data.tag_id:
        try:
            tag = Tag.objects.get(pk=data.tag_id)
        except Tag.DoesNotExist:
            raise HttpError(404, "Tag not found")
    elif data.tag_name:
        try:
            tag = Tag.objects.get(name__iexact=data.tag_name.strip())
        except Tag.DoesNotExist:
            raise HttpError(404, "Tag not found")
    else:
        raise HttpError(400, "Either tag_name or tag_id is required")

    snapshot.remove_tag_ids([tag.pk])

    return {
        "success": True,
        "tag_id": tag.pk,
        "tag_name": tag.name,
    }


router.add_router("", folders_router)
