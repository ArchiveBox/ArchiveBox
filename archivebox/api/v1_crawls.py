__package__ = "archivebox.api"

from contextlib import nullcontext
from pathlib import Path
from typing import cast
from uuid import UUID
from datetime import datetime
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.http import FileResponse, HttpRequest
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone

from django.contrib.auth import get_user_model
from django.contrib.auth.models import User

from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field, StrictBool, StrictInt

from archivebox.core.models import Folder, Snapshot, apply_explicit_status
from archivebox.core.permissions import permits_snapshot_link
from archivebox.config.common import get_config
from archivebox.crawls.models import Crawl
from archivebox.machine.models import ConfigSet
from archivebox.misc.db import sqlite_immediate_transaction_mode
from archivebox.misc.serve_static import RangedFileReader, _is_asgi_request, _stream_ranged_file_async
from archivebox.misc.util import filter_queryset_by_uuid_substring, validate_url

from .auth import API_AUTH_METHODS

router = Router(tags=["Crawl Models"], auth=API_AUTH_METHODS)


class CrawlSchema(Schema):
    TYPE: str = "crawls.models.Crawl"

    id: UUID

    modified_at: datetime
    created_at: datetime
    created_by_id: str
    created_by_username: str

    status: str
    retry_at: datetime | None
    is_paused: bool

    urls: str
    label: str
    notes: str
    max_depth: int
    tags_str: str
    config: dict
    folder_id: UUID | None
    folder_name: str | None = None
    persona_id: UUID | None = None
    persona_name: str | None = None

    @staticmethod
    def resolve_folder_name(obj):
        return obj.folder.name if obj.folder_id else None

    @staticmethod
    def resolve_persona_name(obj):
        return obj.persona.name if obj.persona_id else None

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
    def resolve_config(obj):
        # Redact credential values so REST responses can never leak the raw
        # token/secret/api-key that the operator stored in Crawl.config.
        from archivebox.config.common import redact_sensitive_config

        return redact_sensitive_config(obj.config)

    @staticmethod
    def resolve_snapshots(obj, context):
        if bool(context["request"].__dict__.get("with_snapshots", False)):
            return obj.snapshot_set.all().distinct()
        return Snapshot.objects.none()


class CrawlUpdateSchema(Schema):
    delete_existing_snapshots: StrictBool | None = None
    update_existing_snapshots: StrictBool = True
    config: dict | None = None
    label: str = Field(default="", max_length=64)
    notes: str = ""
    max_depth: StrictInt | None = None
    persona: str | None = None
    folder_id: UUID | None = None
    action: str | None = None
    status: str | None = None
    retry_at: datetime | None = None
    tags: list[str] | None = None
    tags_str: str | None = None


class CrawlPatchResponseSchema(CrawlSchema):
    # Acknowledges the reset even if the crawl must remain paused.
    delete_existing_snapshots: bool = False
    update_existing_snapshots: bool = True


class CrawlCreateSchema(Schema):
    folder_id: UUID | None = None
    urls: list[str]
    max_depth: StrictInt = 0
    tags: list[str] | None = None
    tags_str: str = ""
    label: str = Field(default="", max_length=64)
    notes: str = ""
    config: dict = {}


class CrawlDeleteResponseSchema(Schema):
    success: bool
    crawl_id: str
    deleted_count: int
    deleted_snapshots: int


def normalize_tag_list(tags: list[str] | None = None, tags_str: str = "") -> list[str]:
    if tags is not None:
        return [tag.strip() for tag in tags if tag and tag.strip()]
    return [tag.strip() for tag in tags_str.split(",") if tag.strip()]


@router.get("/crawls", response=list[CrawlSchema], url_name="get_crawls")
def get_crawls(request: HttpRequest):
    return Crawl.objects.select_related("folder", "persona", "created_by").distinct()


def validate_crawl_plugins(config: dict) -> None:
    from archivebox.plugins.discovery import get_plugin_catalog
    from django_abx_plugins.selection import parse_plugin_selection

    # Selection normally ignores missing plugins at execution time. Reject a
    # typo at submission so the caller can correct it before queuing work.
    if "PLUGINS" in config and set(parse_plugin_selection(config["PLUGINS"]) or []).difference(get_plugin_catalog()):
        raise HttpError(400, "Unknown capture plugin")


@router.post("/crawls", response=CrawlSchema, url_name="create_crawl")
def create_crawl(request: HttpRequest, data: CrawlCreateSchema):
    from archivebox.cli.archivebox_add import http_add_label

    try:
        urls = [validate_url(url) for url in data.urls if url and url.strip()]
    except ValueError as err:
        raise HttpError(400, str(err)) from err
    if not urls:
        raise HttpError(400, "At least one URL is required")
    if data.max_depth not in (0, 1, 2, 3, 4):
        raise HttpError(400, "max_depth must be between 0 and 4")

    if data.folder_id is not None:
        folder = get_object_or_404(Folder, pk=data.folder_id)
        if folder.is_smart and not folder.is_container:
            raise HttpError(400, "Choose a regular folder as the destination.")
        data.folder_id = folder.pk
    tags = normalize_tag_list(data.tags, data.tags_str)
    config = dict(data.config or {})
    config.setdefault("PARSER", "url_list")
    config.setdefault("PERMISSIONS", str(get_config().PERMISSIONS))
    validate_crawl_plugins(config)
    try:
        tags_str = ",".join(Crawl.parse_tag_names(tags))
        cast(models.CharField, Crawl._meta.get_field("tags_str")).run_validators(tags_str)
        crawl = Crawl.objects.create(
            urls="\n".join(urls),
            max_depth=data.max_depth,
            tags_str=tags_str,
            folder_id=data.folder_id,
            label=data.label or http_add_label(request.headers.get("Origin", ""), "API"),
            notes=data.notes,
            config=config,
            status=Crawl.StatusChoices.QUEUED,
            retry_at=timezone.now(),
            created_by=request.user if isinstance(request.user, User) else None,
        )
    except ValidationError as error:
        raise HttpError(400, " ".join(error.messages)) from error
    except ValueError as error:
        raise HttpError(400, "Invalid crawl configuration") from error
    return crawl


def get_crawl_by_ref(crawl_id: str):
    return filter_queryset_by_uuid_substring(Crawl.objects.all(), crawl_id).get()


@router.get("/crawl/{crawl_id}", response=CrawlSchema, url_name="get_crawl")
def get_crawl(request: HttpRequest, crawl_id: str, as_rss: bool = False, with_snapshots: bool = False, with_archiveresults: bool = False):
    """Get a specific Crawl by id."""
    setattr(request, "with_snapshots", with_snapshots)
    setattr(request, "with_archiveresults", with_archiveresults)
    crawl = get_crawl_by_ref(crawl_id)

    if crawl and as_rss:
        from archivebox.exports.queryset import normalize_export_query

        query = normalize_export_query(request.GET)
        for key in ("as_rss", "with_snapshots", "with_archiveresults"):
            query.pop(key, None)
        query["crawl_id"] = str(crawl.id)
        query["sort"] = "-bookmarked_at,-created_at,-id"
        query["max_results"] = request.GET.get("limit") or query.get("max_results") or "50"
        return redirect(f"/api/v1/core/snapshots/export/rss?{query.urlencode()}")

    return crawl


def crawl_file(request: HttpRequest, crawl_id: str, path: str):
    from archivebox.plugins.host import host

    context = host.capture_context(request, crawl_id=crawl_id)

    # WHY: .persona holds the crawl's browser logins (cookies.txt, auth.json,
    # chrome_profile). Older crawls kept it as a real directory inside the crawl
    # output, so the resolve() containment check below cannot exclude it. Match
    # serve_static's snapshot rule; casefold covers case-insensitive filesystems.
    if any(part.casefold() == ".persona" for part in Path(path).parts):
        raise HttpError(404, "Crawl file not found")

    crawl_root = Path(context["output_dirs"][0]).resolve()
    file_path = (crawl_root / path).resolve()
    if crawl_root not in file_path.parents:
        raise HttpError(404, "Crawl file not found")
    try:
        file = file_path.open("rb")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        raise HttpError(404, "Crawl file not found")

    response = FileResponse(file)
    # WHY: Django materializes synchronous FileResponse iterators under ASGI.
    # Reuse the static-file adapter so large crawl outputs remain backpressured.
    if _is_asgi_request(request):
        # Crawls can write to a file while it is being served. Keep the
        # advertised length so the client observes completion after cleanup.
        reader = RangedFileReader(file, stop=int(response["Content-Length"]))
        response.streaming_content = _stream_ranged_file_async(reader)
        setattr(response, "_archivebox_fixed_length_file_stream", True)
    response["Cache-Control"] = "no-store, no-cache, max-age=0, must-revalidate"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@router.get("/crawl/{crawl_id}/files/{filename}", auth=None, url_name="crawl_file_root")
def crawl_file_root(request: HttpRequest, crawl_id: str, filename: str):
    return crawl_file(request, crawl_id, filename)


@router.get("/crawl/{crawl_id}/files/{folder}/{filename}", auth=None, url_name="crawl_file_nested_1")
def crawl_file_nested_1(request: HttpRequest, crawl_id: str, folder: str, filename: str):
    return crawl_file(request, crawl_id, f"{folder}/{filename}")


@router.get("/crawl/{crawl_id}/files/{folder}/{subfolder}/{filename}", auth=None, url_name="crawl_file_nested_2")
def crawl_file_nested_2(request: HttpRequest, crawl_id: str, folder: str, subfolder: str, filename: str):
    return crawl_file(request, crawl_id, f"{folder}/{subfolder}/{filename}")


def _crawl_updates(crawl: Crawl, data: CrawlUpdateSchema) -> tuple[dict, dict | None, bool, bool]:
    """Validate the complete request before stopping work or removing files."""
    from archivebox.plugins.discovery import plugins
    from archivebox.config.common import (
        ArchiveBoxConfig,
        SENSITIVE_CONFIG_VALUE_REDACTED,
        build_crawl_config_snapshot,
        crawl_config_defaults,
        normalize_runtime_config,
    )
    from archivebox.personas.importers import validate_persona_name
    from archivebox.personas.models import Persona

    fields = data.model_fields_set
    if data.action not in (None, "start", "pause", "resume", "unpause", "cancel"):
        raise HttpError(400, f"Invalid action: {data.action}")
    if "status" in fields and data.status not in Crawl.StatusChoices.values:
        raise HttpError(400, f"Invalid status: {data.status}")
    updates = data.model_dump(include={"max_depth", "folder_id", "label", "notes"}, exclude_unset=True)
    if "max_depth" in fields and (data.max_depth is None or not 0 <= data.max_depth <= 4):
        raise HttpError(400, "max_depth must be between 0 and 4")
    try:
        if data.tags is not None or data.tags_str is not None:
            names = normalize_tag_list(data.tags, data.tags_str or "")
            updates["tags_str"] = ",".join(Crawl.parse_tag_names(names))
            cast(models.CharField, Crawl._meta.get_field("tags_str")).run_validators(updates["tags_str"])
        if "folder_id" in fields:
            if data.folder_id is not None:
                get_object_or_404(Folder, pk=data.folder_id)
            updates["folder_id"] = Folder.destination(data.folder_id)
        if "persona" in fields:
            name = (data.persona or "").strip()
            valid, reason = validate_persona_name(name)
            if not valid:
                raise HttpError(400, reason)
            cast(models.CharField, Persona._meta.get_field("name")).run_validators(name)
            updates["persona"] = Persona.get_or_create_named(name)
    except ValidationError as error:
        raise HttpError(400, " ".join(error.messages)) from error
    persona = updates.get("persona", crawl.persona)
    persona_changed = persona != crawl.persona
    depth_changed = updates.get("max_depth", crawl.max_depth) != crawl.max_depth
    current = crawl.config or {}
    supplied = {}
    if data.config:
        # Host settings, execution credentials and unrecognized keys cannot
        # invalidate a capture, even if inherited defaults have since changed.
        inputs = normalize_runtime_config({k: v for k, v in data.config.items() if v != SENSITIVE_CONFIG_VALUE_REDACTED})
        keys = ArchiveBoxConfig._crawl_frozen_keys() | plugins.explicit_enabled_keys(inputs)
        supplied = {k: v for k, v in inputs.items() if k in keys}
    # A repeated edit must not restart a crawl because server defaults
    # changed. On a persona switch an explicit empty list still overrides
    # the new persona even if the previous list was empty too.
    if not persona_changed:
        supplied = ConfigSet.overrides(supplied, current)
    validate_crawl_plugins(supplied)
    flags = plugins.explicit_enabled_keys(supplied)
    # Metadata and worker routing don't invalidate captured bytes. In
    # particular, editing retention must never silently delete snapshots.
    metadata = {"PERMISSIONS", "DELETE_AFTER", "CRAWL_AFFINITY"}
    rebuild = (
        persona_changed
        or data.delete_existing_snapshots
        or (depth_changed and data.delete_existing_snapshots is None)
        or bool(supplied.keys() - metadata - flags - {"PLUGINS"})
    )
    overrides = None
    try:
        if rebuild or supplied:
            overrides = {**crawl.config_overrides(), **supplied}
        # A capture edit must not undo the audience chosen through Share.
        # Recheck visibility only when changing persona or permissions.
        check_permissions = persona_changed or "PERMISSIONS" in supplied
        defaults = crawl_config_defaults(get_config(persona=persona)) if rebuild or check_permissions else {}
        if rebuild:
            # Add resolves plugin selection, fallbacks and which keys must
            # stay live. Replace the entire frozen mapping so keys absent
            # under the new persona no longer shadow its runtime settings.
            config = build_crawl_config_snapshot(
                persona=persona,
                overrides={**defaults, **(overrides or {}), "PERMISSIONS": supplied.get("PERMISSIONS", crawl.permissions)},
            )
        elif supplied:
            # Flags are folded into PLUGINS, so the same flag can be supplied
            # repeatedly without appearing in the stored mapping. Resolve it
            # against the saved selection. Rebuilding unrelated defaults here
            # could turn an idempotent edit into a destructive restart.
            inputs = {"PLUGINS": current.get("PLUGINS", ""), **supplied} if flags else supplied
            frozen = build_crawl_config_snapshot(persona=persona, overrides=inputs)
            config = {**current, **{key: frozen[key] for key in inputs.keys() & frozen.keys()}}
            for key in flags - frozen.keys():
                config.pop(key, None)
        else:
            config = dict(current)
        if check_permissions:
            # Changing accounts alone must never publish a private URL.
            permissions = defaults["PERMISSIONS"]
            if not permits_snapshot_link(config.get("PERMISSIONS", crawl.permissions), permissions):
                config["PERMISSIONS"] = permissions
    except ValueError as error:
        raise HttpError(400, "Invalid crawl configuration") from error

    changed = {key for key in config.keys() | current.keys() if config.get(key) != current.get(key)}
    if changed:
        updates["config"] = config
    capture_changed = persona_changed or depth_changed or bool(changed - metadata)
    delete = capture_changed if data.delete_existing_snapshots is None else data.delete_existing_snapshots
    return updates, overrides if changed else None, delete, delete or capture_changed or "CRAWL_AFFINITY" in changed


def _snapshot_edits(crawl, updates, config, user):
    # Only metadata is retroactive. Hook inputs cannot change an existing capture.
    snapshots = crawl.snapshot_set.exclude(status=Snapshot.DELETING_STATE)
    if "folder_id" in updates:
        Folder.move_snapshots(snapshots, crawl.folder_id)
    if "tags_str" in updates:
        names = Crawl.parse_tag_names(crawl.tags_str)
        for snapshot in snapshots.iterator():
            snapshot.save_tags(names, created_by=user if isinstance(user, User) else None)
    if "DELETE_AFTER" in config:
        for snapshot in snapshots.only("pk", "created_at").iterator():
            snapshot.delete_at = None
            snapshot.set_delete_at_from_config(config["DELETE_AFTER"])
            Snapshot.objects.filter(pk=snapshot.pk).update(delete_at=snapshot.delete_at)


@router.patch("/crawl/{crawl_id}", response=CrawlPatchResponseSchema, url_name="patch_crawl")
def patch_crawl(request: HttpRequest, crawl_id: str, data: CrawlUpdateSchema):
    """Restart when the persona, depth or capture settings change.

    delete_existing_snapshots forces or prevents replacement. update_existing_snapshots
    propagates metadata to retained snapshots. Omit status to preserve a pause.
    A requested started state queues work for the runner to claim.
    """
    from archivebox.crawls.locks import crawl_lifecycle_lock

    crawl = get_crawl_by_ref(crawl_id)
    # Resolving a new persona can insert a row. A rejected config in the same
    # request must roll it back without locking the database for routine edits.
    with (
        sqlite_immediate_transaction_mode("default") if data.persona else nullcontext(),
        transaction.atomic() if data.persona else nullcontext(),
    ):
        updates, overrides, delete, capture_edit = _crawl_updates(crawl, data)
    config = ConfigSet.overrides(updates["config"], crawl.config or {}) if "config" in updates else {}
    action = data.action or {"paused": "pause", "sealed": "cancel", "started": "resume", "queued": "resume"}.get(data.status or "")
    # Retained captures keep their leases. Publish the new settings and the
    # scheduler transition together: a second editor must never observe a
    # temporary pause or undo a concurrent explicit pause. File replacement,
    # moving a reservation and switching browser profiles still need teardown.
    exclusive = capture_edit and (
        delete
        or updates.get("persona", crawl.persona) != crawl.persona
        or "CRAWL_AFFINITY" in config
        or updates.get("max_depth", crawl.max_depth) != crawl.max_depth
    )

    # Resolve and validate settings before taking the writer lock or stopping
    # a capture. Only apply that decision to the inputs we actually checked.
    with sqlite_immediate_transaction_mode("default"), transaction.atomic():
        original = crawl
        crawl = get_object_or_404(Crawl.objects.select_for_update(), pk=crawl.pk)
        if (crawl.persona_id, crawl.max_depth, crawl.config) != (original.persona_id, original.max_depth, original.config):
            raise HttpError(409, "Crawl settings changed during update")
        if action == "start" and crawl.status != Crawl.StatusChoices.QUEUED:
            raise HttpError(409, "Crawl is no longer queued")
        if delete:
            crawl.snapshot_set.filter(status=Snapshot.StatusChoices.STARTED).request_delete()
        paused_here = exclusive and crawl.pause()
        if "CRAWL_AFFINITY" in config and crawl.is_paused:
            from archivebox.crawls.locks import _queued_crawls

            # Pause normally reserves the next attempt for the old machine,
            # including across a restart. Explicit reassignment supersedes
            # that reservation. Under the crawl lock drop ONLY the unstarted
            # request, never the running process or a parented claim. The
            # lifecycle lock below must still wait for actual hook teardown.
            _queued_crawls().filter(env__CRAWL_ID=str(crawl.pk), parent_id__isnull=True).delete()

    # Stop admission before waiting on the runner. Filesystem deletion must
    # run outside the DB transaction and finish before changing the persona.
    with crawl_lifecycle_lock(str(crawl.pk)) if exclusive else nullcontext():
        expected_status = crawl.status
        processes = None
        if delete:
            if not Crawl.objects.filter(pk=crawl.pk, status=expected_status, modified_at=crawl.modified_at).exists():
                raise HttpError(409, "Crawl status changed during update")
            processes = crawl.capture_processes()
            crawl.snapshot_set.all().delete()

        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            crawl = get_object_or_404(Crawl.objects.select_for_update(no_key=True), pk=crawl.pk)
            if exclusive and crawl.status != expected_status:
                raise HttpError(409, "Crawl status changed during update")
            if "config" in updates and (crawl.config, crawl.persona_id, crawl.max_depth) != (
                original.config,
                original.persona_id,
                original.max_depth,
            ):
                raise HttpError(409, "Crawl settings changed during update")
            if capture_edit and not exclusive and crawl.status in Crawl.RUNNABLE_STATES and action not in ("pause", "cancel", "start"):
                # Stop admission at the parent only. The existing Process claim
                # blocks a successor until the old hooks have finished. Neither
                # active leases nor individually paused children should change.
                Crawl.objects.filter(pk=crawl.pk).pause()
                updates.update(status=Crawl.StatusChoices.QUEUED, retry_at=data.retry_at or timezone.now())
            if processes is not None:
                from archivebox.progressmonitor.collection import clear_crawl_summary

                processes.delete()
                updates.update(num_uses_succeeded=0, num_uses_failed=0)
                transaction.on_commit(lambda: clear_crawl_summary(crawl.pk), robust=True)
            if delete or "DELETE_AFTER" in config:
                crawl.delete_at = None
                crawl.set_delete_at_from_config(
                    updates.get("config", crawl.config or {}).get("DELETE_AFTER", "0"),
                    started_at=timezone.now() if delete else None,
                )
                updates["delete_at"] = crawl.delete_at
            if not crawl.is_paused and "retry_at" in data.model_fields_set:
                updates["retry_at"] = data.retry_at
            for field, value in updates.items():
                setattr(crawl, field, value)
            if updates:
                crawl.save(
                    update_fields=[*updates, "modified_at"],
                    update_existing_snapshots=data.update_existing_snapshots,
                    config_overrides=overrides,
                )
            if data.update_existing_snapshots and not delete:
                _snapshot_edits(crawl, updates, config, request.user)

            # STARTED is a worker lease. Never manufacture one by assigning
            # status directly or disturb an active worker for a metadata edit.
            if action == "pause" and delete and crawl.status == Crawl.StatusChoices.SEALED:
                # A sealed job cannot pause. Its replacement is a new job
                # and must have a resumable seed even when started paused.
                from archivebox.workers.models import RETRY_AT_MAX

                crawl.update_and_requeue(status=Crawl.StatusChoices.PAUSED, retry_at=RETRY_AT_MAX)
            elif action in ("cancel", "pause"):
                apply_explicit_status(crawl, Crawl.StatusChoices.SEALED if action == "cancel" else Crawl.StatusChoices.PAUSED)
            elif (crawl.is_paused and (paused_here or action in ("resume", "unpause"))) or (
                crawl.status == Crawl.StatusChoices.SEALED and (delete or data.status in Crawl.RUNNABLE_STATES)
            ):
                apply_explicit_status(crawl, Crawl.StatusChoices.QUEUED, when=data.retry_at)
            elif action == "start" or (data.status == "started" and crawl.status == "queued" and "retry_at" not in data.model_fields_set):
                if not crawl.start_now():
                    raise HttpError(409, "Crawl is no longer queued")

        if delete and crawl.status != Crawl.StatusChoices.SEALED:
            # A fresh paused seed is ordinary work for a later Resume.
            urls = crawl.direct_urls(str((crawl.config or {}).get("PARSER") or "auto").strip().lower())
            if urls:
                crawl.create_discovered_snapshots(
                    None,
                    ({"url": url} for url in urls),
                    depth=0,
                    refresh_seeds=True,
                    retry_at=crawl.retry_at,
                )

    setattr(crawl, "delete_existing_snapshots", delete)
    setattr(crawl, "update_existing_snapshots", data.update_existing_snapshots)
    return crawl


@router.delete("/crawl/{crawl_id}", response=CrawlDeleteResponseSchema, url_name="delete_crawl")
def delete_crawl(request: HttpRequest, crawl_id: str):
    crawl = get_crawl_by_ref(crawl_id)
    crawl_id_str = str(crawl.id)
    requested = crawl.stop_for_delete()
    # The worker may already have removed the requested rows. Count the
    # other children after writers stop, including any added during cancellation.
    # Directory resolution and removal must run outside the lifecycle lock.
    crawl = get_crawl_by_ref(crawl_id_str)
    snapshot_count = requested + crawl.snapshot_set.exclude(status=Snapshot.DELETING_STATE).count()
    deleted_count, _ = crawl.delete()
    return {
        "success": True,
        "crawl_id": crawl_id_str,
        "deleted_count": deleted_count,
        "deleted_snapshots": snapshot_count,
    }
