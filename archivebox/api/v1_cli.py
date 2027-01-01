from uuid import UUID

__package__ = "archivebox.api"

import json
from io import StringIO
from typing import Any, cast

from django.http import HttpRequest
from django.shortcuts import get_object_or_404

from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field, model_validator

from archivebox.misc.util import ansi_to_html
from archivebox.core.models import Folder, SnapshotQuerySet
from archivebox.cli import cli_queryset
from archivebox.cli.archivebox_snapshot import SnapshotFilterType


# router for API that exposes archivebox cli subcommands as REST endpoints
router = Router(tags=["ArchiveBox CLI Sub-Commands"])


# Schemas

JSONType = list[Any] | dict[str, Any] | bool | int | str | None
FILTER_PATTERNS_EXAMPLES = [["(site:python.org OR site:sqlite.org) AND ~url:csv"]]


class CLICommandResponseSchema(Schema):
    success: bool
    errors: list[str]
    result: JSONType
    result_format: str = "str"
    stdout: str
    stderr: str


class AddCommandSchema(Schema):
    """Add URLs directly, or put this same JSON object in an Apprise message."""

    @model_validator(mode="wrap")
    @classmethod
    def unwrap_notification(cls, value, handler):
        # Apprise's json:// notifier wraps the configured notification body in
        # `message`. Unwrap once and let the ordinary add schema validate it.
        # Direct requests always retain their existing interpretation.
        if isinstance(value, dict) and "urls" not in value and "message" in value:
            message = value["message"]
            if not isinstance(message, str):
                raise ValueError("Notification message must contain an ArchiveBox add JSON object with urls")
            try:
                command = json.loads(message)
            except ValueError as error:
                raise ValueError("Notification message must contain an ArchiveBox add JSON object with urls") from error
            if not isinstance(command, dict) or "urls" not in command:
                raise ValueError("Notification message must contain an ArchiveBox add JSON object with urls")
            return handler(command)
        return handler(value)

    urls: list[str]
    folder_id: UUID | None = None
    snapshot_ids: list[str] | None = None
    tag: str = ""
    depth: int = 0
    # Omitted limits inherit the persona. Zero explicitly disables a limit.
    max_urls: int | None = None
    crawl_max_size: int | None = None
    crawl_timeout: int | None = None
    snapshot_max_size: int | None = None
    parser: str = "auto"
    plugins: str = ""
    persona: str = "Default"
    only_new: bool | None = None
    update: bool = False
    overwrite: bool = False
    index_only: bool = False


class SnapshotFilterCommandSchema(Schema):
    folder_id: UUID | None = None
    after: float | None = 0
    before: float | None = None
    filter_type: SnapshotFilterType | None = "query"
    filter_patterns: list[str] | None = Field(
        default=None,
        examples=FILTER_PATTERNS_EXAMPLES,
        description=(
            "The default UI query joins these strings with spaces. Adjacent terms use AND. "
            "Other filter types match any supplied pattern. Choose exact for literal URLs."
        ),
    )
    status: str | None = None
    url__icontains: str | None = None
    url__istartswith: str | None = None
    tag: str | None = None
    crawl_id: str | None = None
    limit: int | None = None
    sort: str | None = None
    search: str | None = Field(default=None, description="Optional search mode override, e.g. meta, url or contents.")


class UpdateCommandSchema(SnapshotFilterCommandSchema):
    resume: str | None = None
    batch_size: int = 100
    continuous: bool = False
    index_only: bool = False
    migrate_only: bool = False


class ScheduleCommandSchema(Schema):
    folder_id: UUID | None = None
    import_path: str | None = None
    add: bool = False
    show: bool = False
    foreground: bool = False
    run_all: bool = False
    quiet: bool = False
    every: str | None = None
    tag: str = ""
    depth: int = 0
    only_new: bool | None = None
    update: bool = False
    overwrite: bool = False
    clear: bool = False


class ListCommandSchema(SnapshotFilterCommandSchema):
    as_json: bool = True
    as_html: bool = False
    as_csv: str | None = "timestamp,url"
    with_headers: bool = False


class RemoveCommandSchema(SnapshotFilterCommandSchema):
    timeout: float = 60.0


def snapshot_filter_kwargs(args: SnapshotFilterCommandSchema) -> dict[str, Any]:
    kwargs = args.dict()
    kwargs["filter_patterns"] = kwargs.get("filter_patterns") or []
    kwargs["filter_type"] = args.filter_type or "query"
    return kwargs


@router.post("/add", response=CLICommandResponseSchema, summary="archivebox add [args] [urls]")
def cli_add(request: HttpRequest, args: AddCommandSchema):
    from archivebox.cli.archivebox_add import add, http_add_label
    from archivebox.misc.util import validate_url

    if args.folder_id is not None:
        folder = get_object_or_404(cli_queryset(Folder, "change", user=request.user), pk=args.folder_id)
        if folder.is_smart and not folder.is_container:
            raise HttpError(400, "Choose a regular folder as the destination.")
    config_overrides: dict[str, object] = {}
    if args.only_new is not None:
        config_overrides["ONLY_NEW"] = bool(args.only_new)
    if args.update or args.overwrite:
        config_overrides["ONLY_NEW"] = False
    submitted_urls: str | list[str] = args.urls
    if len(args.urls) == 1:
        try:
            validate_url(args.urls[0])
        except ValueError:
            submitted_urls = args.urls[0]
    else:
        submitted_urls = []
        for url in args.urls:
            try:
                submitted_urls.append(validate_url(url))
            except ValueError:
                continue
        if not submitted_urls:
            raise HttpError(400, "No valid URLs were submitted")
    crawl, snapshots = add(
        urls=submitted_urls,
        label=http_add_label(request.headers.get("Origin", ""), "API"),
        snapshot_ids=args.snapshot_ids,
        tag=args.tag,
        depth=args.depth,
        max_urls=args.max_urls,
        crawl_max_size=args.crawl_max_size,
        crawl_timeout=args.crawl_timeout,
        snapshot_max_size=args.snapshot_max_size,
        index_only=args.index_only,
        plugins=args.plugins,
        persona=args.persona,
        parser=args.parser,
        bg=True,  # Always run in background for API calls
        created_by_id=request.user.pk,
        folder_id=args.folder_id,
        config=config_overrides or None,
    )

    snapshot_ids = [str(snapshot_id) for snapshot_id in snapshots.values_list("id", flat=True)]
    result_payload = {
        "crawl_id": str(crawl.id),
        "supports_crawl_edits": True,
        "num_snapshots": len(snapshot_ids),
        "snapshot_ids": snapshot_ids,
        "queued_urls": args.urls if isinstance(submitted_urls, str) else submitted_urls,
    }
    stdout = request.__dict__.get("stdout")
    stderr = request.__dict__.get("stderr")

    return {
        "success": True,
        "errors": [],
        "result": result_payload,
        "result_format": "json",
        "stdout": ansi_to_html(stdout.getvalue().strip()) if isinstance(stdout, StringIO) else "",
        "stderr": ansi_to_html(stderr.getvalue().strip()) if isinstance(stderr, StringIO) else "",
    }


@router.post("/update", response=CLICommandResponseSchema, summary="archivebox update [args] [filter_patterns]")
def cli_update(request: HttpRequest, args: UpdateCommandSchema):
    """Apply an ArchiveBox query to snapshots the authenticated user can update. Set migrate_only to avoid recapturing."""
    from archivebox.cli.archivebox_update import _build_filtered_snapshots_queryset, update
    from archivebox.core.snapshot_status import normalize_snapshot_status

    try:
        status = normalize_snapshot_status(args.status)
    except ValueError as err:
        raise HttpError(400, str(err)) from err

    update_kwargs = snapshot_filter_kwargs(args)
    update_kwargs["user"] = request.user
    update_kwargs["status"] = status
    update_kwargs["stop_daemon_stack"] = False

    is_filtered_update = any(
        (update_kwargs.get(key) for key in (*SnapshotQuerySet.FILTER_ARG_KEYS, "resume") if key != "filter_type"),
    )
    matched_snapshot_ids = []
    if is_filtered_update:
        try:
            snapshots = _build_filtered_snapshots_queryset(**update_kwargs)
        except ValueError as err:
            raise HttpError(400, str(err)) from err
        matched_snapshot_ids = [str(snapshot_id) for snapshot_id in snapshots.values_list("id", flat=True)]

    update(**update_kwargs)
    stdout = request.__dict__.get("stdout")
    stderr = request.__dict__.get("stderr")
    return {
        "success": True,
        "errors": [],
        "result": {
            "matched_count": len(matched_snapshot_ids),
            "snapshot_ids": matched_snapshot_ids,
        }
        if is_filtered_update
        else None,
        "stdout": ansi_to_html(stdout.getvalue().strip()) if isinstance(stdout, StringIO) else "",
        "stderr": ansi_to_html(stderr.getvalue().strip()) if isinstance(stderr, StringIO) else "",
    }


@router.post("/schedule", response=CLICommandResponseSchema, summary="archivebox schedule [args] [import_path]")
def cli_schedule(request: HttpRequest, args: ScheduleCommandSchema):
    from archivebox.cli.archivebox_schedule import schedule

    if args.folder_id is not None:
        folder = get_object_or_404(cli_queryset(Folder, "change", user=request.user), pk=args.folder_id)
        if folder.is_smart and not folder.is_container:
            raise HttpError(400, "Choose a regular folder as the destination.")
    config_overrides: dict[str, object] = {}
    if args.only_new is not None:
        config_overrides["ONLY_NEW"] = bool(args.only_new)
    if args.update or args.overwrite:
        config_overrides["ONLY_NEW"] = False
    result = schedule(
        created_by_id=request.user.pk,
        import_path=args.import_path,
        add=args.add,
        show=args.show,
        foreground=args.foreground,
        run_all=args.run_all,
        quiet=args.quiet,
        clear=args.clear,
        every=args.every,
        folder_id=args.folder_id,
        tag=args.tag,
        depth=args.depth,
        config=config_overrides or None,
    )

    stdout = request.__dict__.get("stdout")
    stderr = request.__dict__.get("stderr")
    exit_code = result.get("exit_code", 0)
    return {
        "success": exit_code == 0,
        "errors": [f"Crawl runner exited with status {exit_code}."] if exit_code else [],
        "result": result,
        "result_format": "json",
        "stdout": ansi_to_html(stdout.getvalue().strip()) if isinstance(stdout, StringIO) else "",
        "stderr": ansi_to_html(stderr.getvalue().strip()) if isinstance(stderr, StringIO) else "",
    }


@router.post("/search", response=CLICommandResponseSchema, summary="archivebox search [args] [filter_patterns]")
def cli_search(request: HttpRequest, args: ListCommandSchema):
    """Preview an ArchiveBox query. Send the expression as one string in filter_patterns. Access follows the authenticated user."""
    from archivebox.cli.archivebox_snapshot import build_snapshot_queryset

    search_kwargs = snapshot_filter_kwargs(args)
    as_json = search_kwargs.pop("as_json")
    as_html = search_kwargs.pop("as_html")
    as_csv = search_kwargs.pop("as_csv")
    with_headers = search_kwargs.pop("with_headers")
    try:
        snapshots = build_snapshot_queryset(user=request.user, **search_kwargs).select_related("crawl", "crawl__created_by")
    except ValueError as err:
        raise HttpError(400, str(err)) from err

    result_format = "txt"
    if as_json:
        result_format = "json"
        result = [
            json.loads(json.dumps(snapshot.to_dict(extended=True), default=str))
            for snapshot in snapshots.prefetch_related("tags").iterator(chunk_size=500)
        ]
    elif as_html:
        result_format = "html"
        result = "\n".join(snapshot.url for snapshot in snapshots.iterator(chunk_size=500))
    elif as_csv:
        result_format = "csv"
        cols = [col.strip() for col in as_csv.split(",") if col.strip()]
        rows = [snapshot.to_csv(cols=cols, separator=",") for snapshot in snapshots.prefetch_related("tags").iterator(chunk_size=500)]
        result = "\n".join((",".join(cols), *rows) if with_headers else rows)
    else:
        result = "\n".join(snapshot.url for snapshot in snapshots.iterator(chunk_size=500))

    stdout = request.__dict__.get("stdout")
    stderr = request.__dict__.get("stderr")
    return {
        "success": True,
        "errors": [],
        "result": result,
        "result_format": result_format,
        "stdout": ansi_to_html(stdout.getvalue().strip()) if isinstance(stdout, StringIO) else "",
        "stderr": ansi_to_html(stderr.getvalue().strip()) if isinstance(stderr, StringIO) else "",
    }


@router.post("/remove", response=CLICommandResponseSchema, summary="archivebox remove [args] [filter_patterns]")
def cli_remove(request: HttpRequest, args: RemoveCommandSchema):
    """Delete matching snapshots immediately. Preview with POST /api/v1/cli/search first. Use filter_type=exact for literal URLs."""
    from archivebox.cli.archivebox_remove import remove
    from archivebox.core.models import Snapshot

    remove_kwargs = snapshot_filter_kwargs(args)
    timeout_arg = remove_kwargs.pop("timeout")
    timeout = min(float(timeout_arg if timeout_arg is not None else 60.0), 60.0)
    try:
        snapshots_to_remove = cast(SnapshotQuerySet, cli_queryset(Snapshot, "delete", user=request.user).order_by("-created_at")).search(
            **remove_kwargs,
        )
    except ValueError as err:
        raise HttpError(400, str(err)) from err

    if getattr(snapshots_to_remove, "search_partial", False):
        raise HttpError(400, "Search incomplete. No snapshots removed.")
    result = remove(
        yes=True,  # no way to interactively ask for confirmation via API, so we force yes
        snapshots=snapshots_to_remove,
        timeout=timeout,
    )
    stdout = request.__dict__.get("stdout")
    stderr = request.__dict__.get("stderr")
    return {
        "success": bool(result["success"]),
        "errors": [str(result["error"])] if result["error"] else [],
        "result": result,
        "result_format": "json",
        "stdout": ansi_to_html(stdout.getvalue().strip()) if isinstance(stdout, StringIO) else "",
        "stderr": ansi_to_html(stderr.getvalue().strip()) if isinstance(stderr, StringIO) else "",
    }
