"""Derived snapshot exports shared by library views, API requests and the CLI."""

import csv
import hashlib
import json
import sys
from collections.abc import Iterable, Iterator
from contextlib import nullcontext
from copy import copy
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, cast

from archivebox.exports.export_formats import ARCHIVE_FILES, ARCHIVE_FORMATS, METADATA_FORMATS, RECORD_FORMATS
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db.models import Prefetch, QuerySet
from django.http import HttpRequest, QueryDict

from .export_formats import SNAPSHOT_LIST_CHUNK_SIZE

if TYPE_CHECKING:
    from archivebox.core.models import SnapshotQuerySet


EXPORT_FIELDS = (
    "type",
    "schema_version",
    "id",
    "crawl_id",
    "parent_snapshot_id",
    "folder_id",
    "folder_name",
    "created_by_id",
    "created_by_username",
    "persona_id",
    "persona_name",
    "url",
    "title",
    "tags",
    "bookmarked_at",
    "created_at",
    "modified_at",
    "downloaded_at",
    "timestamp",
    "depth",
    "status",
    "fs_version",
    "archive_size",
    "output_size",
)
# Sidebar links identify records by ID. The readable suffix is never a
# filter, even when a stale bookmark outlives a rename.
SIDEBAR_LABEL_PARAMS = {
    "folder_label",
    "tag_label",
    "domain_label",
    "persona_label",
    "importer_label",
    "crawl_schedule_label",
    "crawl_label",
    "crawl_date_label",
}
CREDENTIAL_PARAMETERS = {
    "api_key",
    "key",
    "token",
    "api_token",
    "access_token",
    "password",
    "auth",
    "authorization",
    "csrfmiddlewaretoken",
    "csrf_token",
    "sessionid",
    "cookie",
}
OMITTED_PARAMETERS = CREDENTIAL_PARAMETERS | {
    *SIDEBAR_LABEL_PARAMS,
    "p",
    "page",
    "per_page",
    "limit",
    "offset",
    "_popup",
    "_to_field",
    "_embedded",
    "sidebar",
    "sidebar_sort",
    "job",
    "format",
    "directory",
    "session",
    "public_only",
}


def normalize_export_query(query):
    source = QueryDict(query) if isinstance(query, str) else query
    source = source or {}
    result = QueryDict(mutable=True)
    entries = source.lists() if isinstance(source, QueryDict) else source.items()
    for key, values in sorted(entries):
        if key.lower() not in OMITTED_PARAMETERS and values is not None:
            result.setlist(key, [str(value) for value in (values if isinstance(values, (list, tuple)) else [values])])
    return result


def snapshot_admin_sort(value, request=None, user=None):
    """Resolve Django's numeric changelist columns to stable snapshot fields."""
    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.models import Snapshot
    from django.core.exceptions import FieldDoesNotExist

    model_admin = archivebox_admin._registry[Snapshot]
    columns = list(model_admin.get_list_display(cast(HttpRequest, request)))
    has_actions = (
        bool(model_admin.get_actions(request))
        if request is not None
        else bool(
            user and (user.has_perm("core.change_snapshot") or user.has_perm("core.delete_snapshot")),
        )
    )
    if has_actions:
        columns.insert(0, "action_checkbox")
    ordering = []
    for item in value.split("."):
        index = item.removeprefix("-")
        if not index.isascii() or not index.isdecimal() or len(index) > 4 or int(index) >= len(columns):
            continue
        name = columns[int(index)]
        attr = (getattr(model_admin, name, None) or getattr(Snapshot, name, None)) if isinstance(name, str) else name
        field = getattr(attr, "admin_order_field", None)
        if not field and isinstance(name, str):
            try:
                field = Snapshot._meta.get_field(name).name
            except FieldDoesNotExist:
                continue
        if isinstance(field, str):
            descending = item.startswith("-") != field.startswith("-")
            ordering.append(("-" if descending else "") + field.lstrip("-"))
    return ordering


EXPORT_SORT_FIELDS = frozenset(
    {
        "id",
        "pk",
        "url",
        "title",
        "permissions",
        "created_at",
        "modified_at",
        "bookmarked_at",
        "downloaded_at",
        "timestamp",
        "status",
        "output_size",
        "tag_count",
        "ar_succeeded_count",
    },
)


def get_export_queryset(query, *, user=None, public_only=True, config=None, request=None, selection_before=None, queryset=None):
    from archivebox.core.models import ArchiveResult, Folder, Snapshot
    from archivebox.core.permissions import public_snapshots_queryset, scoped_records
    from archivebox.search.query import (
        SNAPSHOT_PROVENANCE_SCOPES,
        apply_snapshot_filters,
        apply_snapshot_search,
        require_snapshot_provenance_permissions,
    )
    from django.contrib.admin.utils import build_q_object_from_lookup_parameters, prepare_lookup_value
    from django.core.exceptions import FieldDoesNotExist, FieldError
    from django.db.models import Count, Subquery

    params = normalize_export_query(query)
    for api_name, view_name in (("folder_id", "folder"), ("search", "q"), ("status", "snapshot_status")):
        if api_name in params:
            if view_name in params and params.getlist(view_name) != params.getlist(api_name):
                raise ValueError(f"Conflicting {api_name} and {view_name} filters.")
            params.setlist(view_name, params.pop(api_name))
    allowed = {
        "q",
        "search_mode",
        "o",
        "sort",
        "max_results",
        "id__in",
        "id__exact",
        "crawl__id__exact",
        "crawl_id__exact",
        "crawl_id",
        "folder_id",
        "folder_name",
        "created_by_id",
        "created_by_username",
        "created_by_username__iexact",
        "persona_id",
        "persona_name",
        "url__regex",
        "site_scope",
        "domain_search",
        "url__startswith",
        "url__icontains",
        "crawl__created_by__id__exact",
        "crawl__created_by__isnull",
        "created_at__gte",
        "created_at__lt",
        "created_at__lte",
        "created_at__isnull",
        "bookmarked_at__lte",
        "downloaded_at__gte",
        "downloaded_at__lt",
        "downloaded_at__isnull",
    } | {"domain", "folder", "permissions", "snapshot_status", "archiveresult_status", "archive_state", "size", "tag"}
    if public_only and set(params) - allowed:
        raise ValueError("Invalid public snapshot filters.")
    if not public_only:
        require_snapshot_provenance_permissions(params, user=user, request=request)
    # The CLI supplies its permission-filtered rows. Web exports and workers
    # construct their own scope here, before applying any sort or limit.
    scope_user = queryset is None
    if queryset is None:
        queryset = Snapshot.objects.all()
    if selection_before is not None:
        queryset = queryset.filter(created_at__lte=selection_before)
    folders_by_id = None
    if public_only:
        queryset = public_snapshots_queryset(queryset)
        if params.get("folder") or params.get("folder_name"):
            folders_by_id = {f.pk: f for f in Folder.tree(public=True)}
            if request is not None:
                request._public_folder_ids = set(folders_by_id)
    elif user is not None:
        if scope_user:
            queryset = scoped_records(user, queryset)
        if not user.is_superuser and (params.get("folder") or params.get("folder_name")):
            folders_by_id = {f.pk: f for f in scoped_records(user, Folder.objects.all())}
    if folders_by_id is not None and params.get("folder_name"):
        queryset = queryset.filter(folder_id__in=list(folders_by_id))
    # Selection stays lazy: constructing an export must not fetch admin pages,
    # run counts, or load list-card manifests before the writer consumes it.
    try:
        queryset = apply_snapshot_filters(
            queryset,
            domain=params.getlist("domain"),
            site_scopes=params.getlist("site_scope"),
            domain_search=params.get("domain_search"),
            folder_id=params.get("folder"),
            folders_by_id=folders_by_id,
            provenance=params if not public_only else None,
            user=user,
            status=params.get("snapshot_status") if params.get("snapshot_status") in Snapshot.StatusChoices.values else None,
            archive_state=params.get("archive_state"),
            size=params.get("size"),
            archiveresult_status=params.get("archiveresult_status"),
        )
    except (ValueError, ValidationError):
        # Invalid named list filters historically selected no rows.
        return queryset.none()
    if tag := params.get("tag"):
        queryset = queryset.filter(tags__id=tag)
    if permissions := params.get("permissions"):
        queryset = queryset.filter(permissions=permissions)
    controls = {
        *SNAPSHOT_PROVENANCE_SCOPES,
        "q",
        "search_mode",
        "o",
        "sort",
        "max_results",
        "domain",
        "site_scope",
        "domain_search",
        "folder",
        "permissions",
        "snapshot_status",
        "archive_state",
        "size",
        "archiveresult_status",
        "tag",
    }
    lookup_params: dict[str, Iterable[object]] = {}
    for key, values in params.lists():
        if key in controls:
            continue
        lookup = Snapshot.SERIALIZED_FIELDS.get(key, key)
        try:
            field = Snapshot._meta.get_field(lookup.split("__", 1)[0])
        except FieldDoesNotExist as error:
            raise ValueError(f"Invalid snapshot field: {key}") from error
        if field.is_relation and "__" in lookup:
            if field.related_model is None:
                raise ValueError(f"Invalid related snapshot field: {key}")
            suffix = lookup.split("__", 1)[1]
            related_key = suffix.split("__", 1)[0]
            serialized = tuple(path for path in Snapshot.SERIALIZED_FIELDS.values() if "__" in path)
            # Related credential/config fields must not become selectable just
            # because a URL can express an arbitrary Django relation lookup.
            permitted = key in allowed or field.get_lookup(suffix) is not None or related_key in {"pk", field.related_model._meta.pk.name}
            for path in serialized:
                if lookup != path and not lookup.startswith(path + "__"):
                    continue
                model = Snapshot
                terminal = field
                for part in path.split("__"):
                    if model is None:
                        raise ValueError(f"Invalid related snapshot field: {key}")
                    terminal = model._meta.get_field(part)
                    model = terminal.related_model
                # Django permits relation traversal through FK attnames too.
                # An exported ID supports its scalar lookups, never user secrets.
                terminal = getattr(terminal, "target_field") if terminal.is_relation else terminal
                suffix = lookup[len(path) :].removeprefix("__")
                permitted = permitted or not suffix or terminal.get_lookup(suffix) is not None
            if not permitted:
                raise ValueError(f"Invalid related snapshot field: {key}")
        lookup_params[lookup] = [prepare_lookup_value(lookup, value) for value in values]
    try:
        queryset = queryset.filter(build_q_object_from_lookup_parameters(lookup_params))
    except (FieldError, TypeError, ValueError, ValidationError) as error:
        raise ValueError("Invalid snapshot filters.") from error
    ordering = list(queryset.query.order_by or ("-created_at",))
    if sort := params.get("sort"):
        fields = sort.split(",")
        if len(fields) > len(EXPORT_SORT_FIELDS) or any(field.removeprefix("-") not in EXPORT_SORT_FIELDS for field in fields):
            raise ValueError("Invalid snapshot sort.")
        ordering = fields
    elif params.get("o"):
        ordering = snapshot_admin_sort(params["o"], request=request, user=user) + list(queryset.query.order_by)
    if any(isinstance(field, str) and field.lstrip("-") == "ar_succeeded_count" for field in ordering):
        queryset = queryset.annotate(ar_succeeded_count=ArchiveResult.snapshot_count_expr(status=ArchiveResult.StatusChoices.SUCCEEDED))
    if any(isinstance(field, str) and field.lstrip("-") == "tag_count" for field in ordering):
        queryset = queryset.annotate(tag_count=Count("tags", distinct=True))
    queryset = queryset.order_by(*ordering)
    if not queryset.totally_ordered:
        queryset = queryset.order_by(*ordering, "-pk")
    partial = False
    if params.get("q"):
        queryset = apply_snapshot_search(
            queryset,
            params.get("q", ""),
            search_mode=params.get("search_mode"),
            config=config,
            public=public_only,
        )
        partial = getattr(queryset, "search_partial", False)
    queryset = queryset.distinct()
    if limit := params.get("max_results"):
        try:
            limit = int(limit)
        except ValueError as error:
            raise ValueError("Invalid snapshot export limit.") from error
        if limit <= 0:
            raise ValueError("Invalid snapshot export limit.")
        queryset = queryset.filter(pk__in=Subquery(queryset.values("pk")[:limit]))
    cast("SnapshotQuerySet", queryset).search_partial = partial
    return queryset


def selection_digest(snapshots, *, stream_queryset=False):
    digest = hashlib.sha256()
    if stream_queryset:
        # Export sorts only use snapshot values or one annotation per snapshot,
        # so changing outer order cannot change DISTINCT membership. An inner
        # max_results subquery keeps its own ordering and selection.
        ids = snapshots.order_by("pk").values_list("pk", flat=True).iterator(chunk_size=1000)
    else:
        ids = snapshots.values_list("pk", flat=True) if hasattr(snapshots, "values_list") else snapshots
        ids = sorted(str(pk) for pk in ids)
    for pk in ids:
        digest.update(str(pk).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def iter_snapshot_json(queryset: QuerySet, *, include_private_fields=True, visible_folders=None) -> Iterator[dict[str, object]]:
    from archivebox.core.models import Snapshot, SnapshotTag

    fields = tuple(dict.fromkeys(Snapshot.SERIALIZED_FIELDS.values()))
    if include_private_fields:
        fields += ("config", "notes")
    rows = queryset.values(*fields).iterator(chunk_size=SNAPSHOT_LIST_CHUNK_SIZE)
    while batch := list(islice(rows, SNAPSHOT_LIST_CHUNK_SIZE)):
        tags_by_snapshot = {row["id"]: [] for row in batch}
        tag_rows = (
            SnapshotTag.objects.filter(snapshot_id__in=tags_by_snapshot).order_by("tag__name").values_list("snapshot_id", "tag__name")
        )
        for snapshot_id, tag_name in tag_rows:
            tags_by_snapshot[snapshot_id].append(tag_name)

        for row in batch:
            if row["folder_id"] and visible_folders is not None and row["folder_id"] not in visible_folders:
                row["folder_id"] = row["folder__name"] = None
            yield Snapshot.serialize_record(row, tags_by_snapshot[row["id"]], jsonl=True, include_private_fields=include_private_fields)


def write_snapshot_metadata(snapshots, format, output, *, request=None, include_private_fields=True, visible_folders=None):

    if format == "rss":
        from archivebox.exports.rss import _write_spooled_snapshots_rss

        if request is None:
            from io import BytesIO
            from urllib.parse import urlsplit

            from archivebox.config.common import get_config
            from archivebox.core.routes_util import configured_base_urls
            from django.core.handlers.wsgi import WSGIRequest

            origins = configured_base_urls(get_config().BASE_URL)
            origin = urlsplit(origins[0] if origins else "http://localhost:8000")
            request = WSGIRequest(
                {
                    "REQUEST_METHOD": "GET",
                    "PATH_INFO": "/admin/core/snapshot/export.rss",
                    "SERVER_NAME": origin.hostname,
                    "SERVER_PORT": str(origin.port or (443 if origin.scheme == "https" else 80)),
                    "HTTP_HOST": origin.netloc,
                    "wsgi.url_scheme": origin.scheme,
                    "wsgi.input": BytesIO(),
                },
            )
            request.user = AnonymousUser()
            setattr(request, "archivebox_config", get_config())
        public_only = request.GET.get("public_only") == "1"
        request = copy(request)
        setattr(request, "GET", normalize_export_query(request.GET))
        if public_only:
            request.GET["public_only"] = "1"
        # A crawl can hold megabytes of intake. Select only the fields needed
        # by RSS (including archive_path_from_db). Prefetch tags
        # into lists so cached related QuerySets cannot retain completed batches.
        rss_snapshots = (
            snapshots.select_related("crawl__created_by")
            .prefetch_related(Prefetch("tags", to_attr="_rss_export_tags"))
            .only(
                "id",
                "url",
                "title",
                "timestamp",
                "bookmarked_at",
                "created_at",
                "modified_at",
                "fs_version",
                "crawl_id",
                "crawl__id",
                "crawl__created_by_id",
                "crawl__created_by__id",
                "crawl__created_by__username",
            )
        )
        _write_spooled_snapshots_rss(request, snapshots=rss_snapshots.iterator(chunk_size=100), output=output)
        return
    if format == "txt":
        for url in snapshots.values_list("url", flat=True).iterator(chunk_size=1000):
            output.write(url + "\n")
        return
    if format not in {"csv", "jsonl"}:
        raise ValueError("Select RSS, CSV, or JSONL.")
    writer = csv.DictWriter(output, fieldnames=list[str](EXPORT_FIELDS), quoting=csv.QUOTE_ALL) if format == "csv" else None
    if writer:
        writer.writeheader()
    # Web exports drop these fields below; do not fetch or serialize them.
    folders = visible_folders
    if request is not None and (not request.user.is_superuser or request.GET.get("public_only") == "1"):
        from archivebox.core.models import Folder

        reader = None if request.GET.get("public_only") == "1" else request
        from django.utils.functional import SimpleLazyObject

        # Unfiled rows carry no folder metadata. Reuse the public selection
        # check when it has already loaded the permitted paths for this export.
        folders = getattr(request, "_public_folder_ids", None)
        if folders is None:
            folders = SimpleLazyObject(lambda: {folder.pk for folder in Folder.tree(public=True, request=reader)})
    for record in iter_snapshot_json(snapshots, include_private_fields=include_private_fields and request is None, visible_folders=folders):
        row = {field: record[field] for field in EXPORT_FIELDS}
        if writer:
            writer.writerow(row)
        else:
            output.write(json.dumps(row, ensure_ascii=False) + "\n")


def export_queryset(
    queryset,
    format,
    *,
    output=None,
    request=None,
    include_private_fields=False,
    visible_folders=None,
    parts=False,
    previous=None,
    **archive_options,
):
    """Write an already authorized selection, preserving its filters, ordering and limits."""
    from archivebox.core.models import Snapshot
    from archivebox.misc.jsonl import write_record_table

    snapshots = issubclass(queryset.model, Snapshot)
    if snapshots and format in ARCHIVE_FORMATS:
        from archivebox.exports.snapshot_exports import export_snapshot_part, export_snapshots_to_directory

        if not isinstance(output, Path) or not output.is_absolute():
            raise ValueError("Archive exports require --output with an absolute destination directory.")
        if parts and format in ARCHIVE_FILES:
            return export_snapshot_part(queryset, format=format, destination=output, previous=previous, **archive_options)
        return export_snapshots_to_directory(queryset, format=format, destination=output, **archive_options)

    # Snapshot metadata has its own public field projection. Never pass
    # snapshots to the generic model serializer, even for an unknown format.
    if format not in (METADATA_FORMATS if snapshots else RECORD_FORMATS):
        raise ValueError("Select an export format.")
    # Only files opened here belong to this call. HTTP spools and stdout
    # must stay open for the caller.
    destination = output.open("x", encoding="utf-8", newline="") if isinstance(output, Path) else nullcontext(output or sys.stdout)
    with destination as stream:
        if snapshots:
            write_snapshot_metadata(
                queryset,
                format,
                stream,
                request=request,
                include_private_fields=include_private_fields,
                visible_folders=visible_folders,
            )
        else:
            write_record_table((row.to_json() for row in queryset.iterator(chunk_size=32)), format=format, stream=stream)


def to_json(queryset, with_headers: bool = False) -> str:
    """Generate JSON index from snapshots"""
    from datetime import UTC, datetime

    from archivebox.config import VERSION
    from archivebox.config.common import get_config
    from archivebox.misc.util import to_json

    config = get_config()

    MAIN_INDEX_HEADER = (
        {
            "info": "This is an index of site data archived by ArchiveBox: The self-hosted web archive.",
            "schema": "archivebox.index.json",
            "copyright_info": config.FOOTER_INFO,
            "meta": {
                "project": "ArchiveBox",
                "version": VERSION,
                "git_sha": VERSION,
                "website": "https://ArchiveBox.io",
                "docs": "https://github.com/ArchiveBox/ArchiveBox/wiki",
                "source": "https://github.com/ArchiveBox/ArchiveBox",
                "issues": "https://github.com/ArchiveBox/ArchiveBox/issues",
                "dependencies": {},
            },
        }
        if with_headers
        else {}
    )

    snapshots = queryset.select_related("folder", "crawl__created_by", "crawl__persona")
    snapshot_dicts = [s.to_dict(extended=True, static_export=True) for s in snapshots.iterator(chunk_size=500)]

    if with_headers:
        output = {
            **MAIN_INDEX_HEADER,
            "num_links": len(snapshot_dicts),
            "updated": datetime.now(UTC),
            "last_run_cmd": sys.argv,
            "links": snapshot_dicts,
        }
    else:
        output = snapshot_dicts
    return to_json(output, indent=4, sort_keys=True)


def to_csv(queryset, cols: list[str] | None = None, header: bool = True, separator: str = ",", ljust: int = 0) -> str:
    """Generate CSV output from snapshots"""
    cols = cols or ["timestamp", "is_archived", "url"]
    header_str = separator.join(col.ljust(ljust) for col in cols) if header else ""
    row_strs = (s.to_csv(cols=cols, ljust=ljust, separator=separator) for s in queryset.iterator(chunk_size=500))
    return "\n".join((header_str, *row_strs))
