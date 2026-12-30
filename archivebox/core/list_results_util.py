"""ArchiveResult summaries for snapshot list pages.

The public index and the admin snapshot changelist show, per snapshot:
progress counts, per-plugin sizes, one file icon per successful plugin
(linking to its detail card), a favicon and a thumbnail.

Loading every result as a model instance with its ``output_files`` manifest
used to dominate these pages: model construction (field converters, signals,
descriptors) for every row, plus decoding manifests nothing renders. Here:

- every result is one plain value row, never a model instance;
- single-result plugin sizes come from the materialized ``output_size`` column;
- multi-hook plugin sizes deduplicate their shared manifest paths;
- the same query ships ``output_files`` as text for favicons, thumbnail candidates
  and multi-hook groups. Plugin icons link to detail cards using status and stored
  size and a database existence check, without resolving a file. Other rows
  never transfer their manifests.
- SQLite and PostgreSQL project explicit thumbnail/favicon paths to one metadata entry;
  shared-file size deduplication and fallback path selection keep full manifests.

List pages must never read the archive filesystem; nothing here does.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
from operator import attrgetter
from typing import TYPE_CHECKING, Any

from django.db import connection
from django.db.models import (
    Aggregate,
    BooleanField,
    Case,
    CharField,
    Exists,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.expressions import Col, RawSQL
from django.db.models.functions import Cast, JSONArray
from django.db.models.base import DEFERRED

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.routes_util import build_snapshot_url, domain_favicon_url
from archivebox.plugins.discovery import get_snapshot_role_names, get_snapshot_role_outputs
from django_compact_uuid import compact_uuid

if TYPE_CHECKING:
    from collections.abc import Iterable


_UNRESOLVED = object()


class _LinkManifest(Func):
    """Project an explicit output path; preserve the full manifest for fallback."""

    def __init__(self, *expressions, **extra):
        super().__init__(*expressions, output_field=TextField(), **extra)

    _whitespace = " \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"

    def as_sql(self, compiler, connection, function=None, template=None, arg_joiner=None, **extra_context):
        return compiler.compile(Cast(self.source_expressions[0], output_field=TextField()))

    def as_sqlite(self, compiler, connection, **extra_context):
        manifest, manifest_params = compiler.compile(self.source_expressions[0])
        plugin, plugin_params = compiler.compile(self.source_expressions[1])
        output, output_params = compiler.compile(self.source_expressions[2])
        # Match str.strip(), exact-key precedence and the resolver's traversal
        # rejection. Text-output plugins and shared-file sizes bypass projection.
        raw_path = "'$.' || json_quote(raw)"
        alternate = "substr(raw, length(prefix) + 1)"
        alternate_path = f"'$.' || json_quote({alternate})"
        requested = self.extra.get("requested_paths", ())

        def project(key, path):
            if not requested:
                # A hook may select a different cover from its main output.
                # Look up those few keys without shipping every saved asset.
                metadata, params = compiler.compile(self.source_expressions[3])
                assert not params
                return f"""(SELECT json_group_object(k, json_extract({manifest}, '$.' || json_quote(k)))
                    FROM (SELECT {key} AS k UNION ALL
                          SELECT json_extract(value, '$.contentUrl') FROM json_each({metadata}, '$."@graph"')
                          WHERE CASE WHEN type = 'object' THEN json_extract(value, '$.contentUrl') <> {key} END)
                    WHERE typeof(k) = 'text' AND json_type({manifest}, '$.' || json_quote(k)) IS NOT NULL)"""
            # Only an explicit primary needs extra lookups. Keep present JSON
            # nulls distinct from absent keys without scanning json_each().
            return f"""(SELECT json_group_object(k, json_extract({manifest}, '$.' || json_quote(k)))
                FROM (SELECT {key} AS k UNION ALL SELECT %s UNION ALL SELECT %s)
                WHERE json_type({manifest}, '$.' || json_quote(k)) IS NOT NULL)"""

        sql = f"""(SELECT CASE
            WHEN substr(raw, 1, length(prefix)) = prefix
                AND length(raw) > length(prefix)
                AND instr('/' || raw || '/', '/../') = 0 THEN CASE
                WHEN json_type({manifest}, {raw_path}) = 'object'
                    THEN {project("raw", raw_path)}
                WHEN json_type({manifest}, {alternate_path}) = 'object'
                    THEN {project(alternate, alternate_path)}
                ELSE {manifest} END
            ELSE {manifest} END
            FROM (SELECT trim({output}, %s) AS raw, {plugin} || '/' AS prefix LIMIT 1)
        )"""
        if requested:
            # Replay reads the value directly. Avoid copying a full fallback
            # manifest to clear the JSON subtype used only by packed list rows.
            branch = [*manifest_params * 2, *requested, *manifest_params]
            return sql, (*branch * 2, *manifest_params * 2, *output_params, self._whitespace, *plugin_params)
        # SQLite propagates json_object's JSON subtype through CASE. Clear it
        # before packing rows so the manifest stays undecoded text, just like
        # the full-manifest branches, rather than becoming a nested object.
        return f"({sql} || '')", (*manifest_params * 8, *output_params, self._whitespace, *plugin_params)

    def as_postgresql(self, compiler, connection, **extra_context):
        manifest, manifest_params = compiler.compile(self.source_expressions[0])
        plugin, plugin_params = compiler.compile(self.source_expressions[1])
        output, output_params = compiler.compile(self.source_expressions[2])
        alternate = "substr(raw, length(prefix) + 1)"
        requested = self.extra.get("requested_paths", ())

        def project(key):
            if not requested:
                metadata, params = compiler.compile(self.source_expressions[3])
                assert not params
                graph = f"{metadata} -> '@graph'"
                return f"""(SELECT jsonb_object_agg(k, {manifest} -> k)::text
                    FROM (SELECT {key} AS k UNION ALL SELECT node ->> 'contentUrl'
                          FROM jsonb_array_elements(CASE WHEN jsonb_typeof({graph}) = 'array'
                              THEN {graph} ELSE '[]'::jsonb END) AS nodes(node) WHERE node ->> 'contentUrl' <> {key}) AS keys
                    WHERE {manifest} ? k)"""
            return f"""(SELECT jsonb_object_agg(k, {manifest} -> k)::text
                FROM unnest(ARRAY[{key}, %s, %s]::text[]) AS keys(k) WHERE {manifest} ? k)"""

        sql = f"""(SELECT CASE
            WHEN left(raw, length(prefix)) = prefix
                AND length(raw) > length(prefix)
                AND strpos('/' || raw || '/', '/../') = 0 THEN CASE
                WHEN jsonb_typeof({manifest} -> raw) = 'object'
                    THEN {project("raw")}
                WHEN jsonb_typeof({manifest} -> {alternate}) = 'object'
                    THEN {project(alternate)}
                ELSE {manifest}::text END
            ELSE {manifest}::text END
            FROM (SELECT btrim({output}, %s) AS raw, {plugin} || '/' AS prefix LIMIT 1) AS paths
        )"""
        if requested:
            branch = [*manifest_params * 2, *requested, *manifest_params]
            return sql, (*branch * 2, *manifest_params * 2, *output_params, self._whitespace, *plugin_params)
        return sql, (*manifest_params * 8, *output_params, self._whitespace, *plugin_params)


class _ListPlugin(Func):
    """Read wide rows' plugin names from the index, including inside a grid subquery."""

    def __init__(self, *expressions, **extra):
        super().__init__(*expressions, output_field=CharField(), **extra)

    def as_sqlite(self, compiler, connection, **extra_context):
        column, grid = self.source_expressions
        assert isinstance(column, Col) and isinstance(grid, Value)
        table = compiler.quote_name(column.alias)
        # Unary + prevents SQLite from doing a rowid lookup that would
        # walk the same overflow chain to get the plugin after the manifest.
        sql = f"""CASE WHEN (%s OR {table}.status != %s)
                AND (octet_length({table}.output_files) > 4096
                  OR octet_length({table}.output_json) > 4096
                  OR octet_length({table}.output_str) > 4096)
           THEN (SELECT sibling.plugin FROM core_archiveresult sibling
                 WHERE sibling.snapshot_id = {table}.snapshot_id
                   AND +sibling.rowid = {table}.rowid)
           ELSE {table}.plugin END"""
        return sql, (grid.value, ArchiveResult.StatusChoices.SUCCEEDED)


class _HasSavedOutput(Func):
    """Stop at one saved file; hook scripts/logs alone are not captured output."""

    def __init__(self, *expressions, **extra):
        super().__init__(*expressions, output_field=BooleanField(null=True), **extra)

    def _sql(self, compiler, iterator, object_check):
        manifest, params = compiler.compile(self.source_expressions[0])
        return (
            f"CASE WHEN {manifest} = '{{}}' THEN NULL ELSE EXISTS ("
            f"SELECT 1 FROM {iterator}({manifest}) AS files WHERE {object_check} "
            "AND LOWER(files.key) NOT LIKE %s AND LOWER(files.key) NOT LIKE %s AND LOWER(files.key) NOT LIKE %s) END",
            (*params, *params, "%.pid", "%.log", "%.sh"),
        )

    def as_sqlite(self, compiler, connection, **extra_context):
        sql, params = self._sql(compiler, "json_each", "files.type = 'object'")
        column = self.source_expressions[0]
        # Only a direct ArchiveResult column has a rowid for incremental I/O.
        if connection.get_database_version() < (3, 43) or not isinstance(column, Col) or column.target.model is not ArchiveResult:
            return sql, params
        # octet_length reads the record header without copying the JSON. Keep
        # small manifests in native SQL to avoid acquiring the GIL per result.
        manifest, _ = compiler.compile(column)
        table = compiler.quote_name(column.alias)
        prefix = f"CASE WHEN octet_length({manifest}) > 4096 THEN archivebox_saved_output_prefix({table}.rowid) END"
        return f"COALESCE({prefix}, {sql})", params

    def as_postgresql(self, compiler, connection, **extra_context):
        return self._sql(compiler, "jsonb_each", "jsonb_typeof(files.value) = 'object'")


def snapshot_output_files(snapshots, *, filetype=None, plugins=None, succeeded_only=False):
    """Batch saved output metadata for the authorized page, in display order."""
    from archivebox.search.language import MatchingOutputFiles, filter_output_plugins

    snapshots = list(snapshots)
    files = {snapshot.pk: {} for snapshot in snapshots}
    manifest = MatchingOutputFiles(filetype) if filetype else "output_files"
    results = ArchiveResult.objects.filter(snapshot_id__in=files).order_by()
    results = filter_output_plugins(results, filetype)
    if connection.vendor == "postgresql":
        # A left-over empty manifest has no files to project. Avoid running
        # jsonb_each or transferring a null aggregate per attempted plugin.
        results = results.exclude(output_files={})
    if plugins is not None:
        results = results.filter(plugin__in=plugins)
    if succeeded_only:
        results = results.filter(status=ArchiveResult.StatusChoices.SUCCEEDED)
    for snapshot_id, plugin, outputs in results.values_list("snapshot_id", "plugin", manifest):
        if not isinstance(outputs, dict):
            continue
        for path, metadata in outputs.items():
            if not isinstance(metadata, dict) or str(metadata.get("size")) == "0":
                continue
            if resolved := ArchiveResult._resolve_output_file_path(plugin, path, outputs):
                size = ArchiveResult._coerce_output_file_size(metadata.get("size"))
                # Multiple hooks may reference the same snapshot-relative file.
                if resolved not in files[snapshot_id] or files[snapshot_id][resolved].get("size", 0) < size:
                    # An unknown size can still be played. Preserve the distinction
                    # from a confirmed zero-byte body through card selection.
                    files[snapshot_id][resolved] = {**metadata, "size": size} if "size" in metadata else metadata
    return [(snapshot, files[snapshot.pk]) for snapshot in snapshots]


@lru_cache(maxsize=1)
def _preview_metadata_readers():
    from archivebox.plugins.discovery import plugin_modules

    # Like the other presentation hooks, a reader is trusted plugin code.
    # A snapshot can supply data but cannot select an arbitrary module or file.
    return tuple(
        (pattern, reader)
        for module in plugin_modules("cards").values()
        for pattern, reader in getattr(module, "snapshot_preview_metadata", {}).items()
    )


def preview_metadata_reader(plugin, name):
    path = f"{plugin}/{name}"
    return next((read for pattern, read in _preview_metadata_readers() if fnmatchcase(path, pattern)), None)


def is_preview_metadata(plugin, name):
    # Only these producers supply JSON for cards. Keep arbitrary captured
    # responses off the authenticated admin origin.
    return (plugin in ("ytdlp", "podcast_archiver") and name.endswith(".info.json")) or preview_metadata_reader(plugin, name) is not None


def snapshot_preview_metadata(request, snapshot, plugin, filename):
    """Share the bounded metadata readers between authorized snapshot and library views."""
    from abx_plugins.plugins.base.filesystem import resolve_contained_file
    from django.conf import settings
    from django.http import Http404

    if not is_preview_metadata(plugin, filename):
        raise Http404("Unknown preview metadata")
    results = (
        snapshot.archiveresult_set.filter(plugin=plugin, status=ArchiveResult.StatusChoices.SUCCEEDED)
        .only("plugin", "output_files")
        .order_by("id")
    )
    for result in results:
        try:
            if output_path := result.output_file_path(filename):
                break
        except (TypeError, ValueError, OverflowError):
            continue
    else:
        raise Http404("Snapshot metadata does not exist")
    root = snapshot.output_dir
    try:
        limit = 8 * 1024 * 1024
        try:
            with resolve_contained_file(root, output_path) as (source, _), source.open("rb") as stream:
                data = stream.read(limit + 1)
        except FileNotFoundError:
            # A runner can evict the JSON independently of the audio
            # and cover. Read only the catalogued key for this snapshot,
            # with the same byte limit even if its recorded size is stale.
            from archivebox.storage.replay import RemoteFileReader, recorded_output

            if "archive_remote" not in settings.STORAGES or not recorded_output(
                request,
                snapshot,
                root,
                output_path,
                case_sensitive=True,
            ):
                raise
            remote = RemoteFileReader(root / output_path)
            remote.stop = limit + 1
            remote.open()
            data = b"".join(remote)
        if len(data) > limit:
            raise Http404("Preview metadata too large")
        reader = preview_metadata_reader(plugin, filename)
        return (reader(data, snapshot.url) if reader else json.loads(data)), result
    except (OSError, ValueError, RecursionError) as exc:
        raise Http404("Preview metadata unavailable") from exc


def snapshot_preview_metadata_response(request, snapshot, plugin, filename):
    from django.http import Http404, JsonResponse

    request.archivebox_cache_policy = "private"
    request.archivebox_snapshot = snapshot
    value, _ = snapshot_preview_metadata(request, snapshot, plugin, filename)
    # Re-encode bounded JSON so a mislabeled page can never
    # be served as active content on either viewer origin.
    try:
        response = JsonResponse(value, safe=False, json_dumps_params={"allow_nan": False})
    except (OSError, ValueError, RecursionError) as exc:
        raise Http404("Preview metadata unavailable") from exc
    response.headers["Vary"] = "Cookie"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def snapshot_related_files(snapshots, plugins, context, *, media=False):
    """Batch links to saved artwork and metadata without reading the archive."""
    from django.urls import reverse

    from archivebox.plugins.cards import file_references

    related = {}
    for snapshot, files in snapshot_output_files(snapshots, plugins=plugins, succeeded_only=True):
        urls = related[snapshot.pk] = {}
        for file in file_references(snapshot, files, context):
            path = file["path"]
            plugin, _, name = path.partition("/")
            if plugin not in plugins or not name:
                continue
            if is_preview_metadata(plugin, name):
                query = {"metadata": 1}
            elif media and file["mimetype"].startswith(("image/", "video/", "audio/")):
                # Play original media on the isolated snapshot origin, including
                # range requests. Only data previews need the admin origin.
                urls[path] = file["raw_url"]
                continue
            elif file["mimetype"].startswith("image/"):
                query = {"thumbnail": 1}
            else:
                continue
            # Admin previews are immutable, even after a recapture replaces
            # a sidecar at the same path.
            if snapshot.modified_at:
                query["v"] = int(snapshot.modified_at.timestamp() * 1000)
            urls[path] = reverse("admin:core_snapshot_preview", args=(snapshot.pk, plugin, name), query=query)
    return related


def snapshot_articles(snapshots):
    """Choose one reader card per snapshot in detail stack order."""
    from archivebox.plugins.output_groups import output_plugin_order
    from archivebox.search.language import article_results

    # Reuse the search predicate even when the user edits the default query.
    # Fetch only article providers, never the potentially large web manifests.
    results = (
        article_results()
        .filter(snapshot_id__in=[obj.pk for obj in snapshots])
        .only(
            "snapshot_id",
            "plugin",
            "output_size",
            "output_files",
            "output_str",
        )
    )
    selected = {}
    for result in results.order_by():
        key = (output_plugin_order(result.plugin).sort_key(result.output_size), result.pk)
        if result.snapshot_id not in selected or key < selected[result.snapshot_id][0]:
            selected[result.snapshot_id] = (key, result)
    return {pk: result for pk, (_, result) in selected.items()}


def favicon_results():
    """Use the declared icon priorities and output paths for compact domain rows."""
    # Domains prefetch many captures at once. Keep the full hook metadata
    # deferred here, just as for captures created before JSON-LD was emitted.
    return (
        ArchiveResult.objects.filter(plugin__in=get_snapshot_role_names("list_icon"), status=ArchiveResult.StatusChoices.SUCCEEDED)
        .only("id", "snapshot_id", "plugin", "status", "output_str", "output_files")
        .order_by("plugin", "id")
    )


def snapshot_favicon_paths(results):
    paths = {}
    successful = (result for result in results if result.status == ArchiveResult.StatusChoices.SUCCEEDED)
    for result, selected in get_snapshot_role_outputs(successful, "list_icon"):
        try:
            output_path = selected or result.embed_path()
        except (TypeError, ValueError, OverflowError):
            continue
        if output_path:
            paths[output_path] = None
    # Different hooks can describe the same saved icon. On an image error,
    # trying that same path again adds a request, not another candidate.
    return paths


def snapshot_favicon_data(snapshot_id, results, *, request, url=""):
    urls = [build_snapshot_url(str(snapshot_id), path, request=request) for path in snapshot_favicon_paths(results)]
    if not urls and url and (icon := domain_favicon_url(url)):
        urls.append(icon)
    return {"url": urls[0], "fallbacks": ",".join(urls[1:])} if urls else None


@dataclass(slots=True, eq=False)
class ListResult:
    """One ArchiveResult as list pages read it: a value row, not a model instance.

    Duck-types the attributes and ``embed_path()`` that icon, favicon and
    thumbnail rendering read from ArchiveResult instances. Ids are hex
    strings, the way CompactUUIDs print.
    """

    id: str
    snapshot_id: str
    plugin: str
    status: str
    output_size: int
    output_str: str
    # Undecoded JSON for link resolution and multi-hook size deduplication.
    output_files_json: str | None = None
    has_saved_output: int | bool | None = None
    hook_name: str = ""
    output_json: dict[str, Any] | None = None
    _embed_path: Any = _UNRESOLVED
    _output_files: dict[str, dict[str, Any]] | None = None
    _retain_output_files: bool = True

    def output_file_map(self) -> dict[str, dict[str, Any]]:
        if self._output_files is not None:
            return self._output_files
        if self.output_files_json is None:
            raise LookupError(f"output files of {self.plugin} result {self.id} were not loaded for this list page")
        output_files = json.loads(self.output_files_json) or {}
        if self._retain_output_files:
            self._output_files = output_files
        return output_files

    def embed_path(self) -> str | None:
        if self._embed_path is _UNRESOLVED:
            self._embed_path = ArchiveResult.resolve_embed_path(self.plugin, self.output_str, self.output_file_map())
        return self._embed_path

    def icon_anchor(self) -> str | None:
        from archivebox.plugins.discovery import get_plugin_name, plugin_output_is_text

        # Match the resolver's rejection of legacy absolute output paths.
        if self.output_str and self.output_str.lstrip().startswith("/") and not plugin_output_is_text(self.plugin):
            return None
        if self.has_saved_output or (self.has_saved_output is None and ArchiveResult.resolve_embed_path(self.plugin, self.output_str, {})):
            return get_plugin_name(self.plugin)
        return None


@dataclass(slots=True, eq=False)
class SnapshotListResults:
    """Everything list pages display about one snapshot's ArchiveResults."""

    # Results with a plugin, ordered by plugin then id (creation order).
    results: list[ListResult] = field(default_factory=list)
    # Legacy rows without a plugin only count towards admin progress totals.
    unnamed_status_counts: Counter[str] = field(default_factory=Counter)
    thumbnail_result: ArchiveResult | None = None
    thumbnail_image_paths: tuple[tuple[str, str], ...] = ()

    @property
    def status_counts(self) -> Counter[str]:
        # UUIDv7 order puts a later report last. Count the current status
        # once per hook even when it saved several independently usable files.
        latest = {(r.plugin, r.hook_name): r.status for r in self.results}
        return Counter(latest.values())

    @property
    def output_sizes(self) -> dict[str, int]:
        from archivebox.plugins.output_groups import plugin_output_sizes

        return plugin_output_sizes(self.results)

    def first_succeeded_by_plugin(self, *, with_output: bool = False) -> dict[str, ListResult]:
        """First successful result per plugin; optionally only results that saved bytes."""
        first: dict[str, ListResult] = {}
        for result in self.results:
            if result.status == ArchiveResult.StatusChoices.SUCCEEDED and (result.output_size > 0 or not with_output):
                first.setdefault(result.plugin, result)
        return first


def load_snapshot_list_results(
    snapshots: Iterable[Any],
    *,
    images_only: bool = False,
    grid: bool = False,
) -> dict[Any, SnapshotListResults]:
    """Load a page of snapshots' results in one query, keyed by snapshot id.

    Embed paths and each snapshot's thumbnail card are resolved here, from the
    same rows, so rendering never queries per snapshot or per result.
    """
    from archivebox.plugins.discovery import get_snapshot_thumbnail_image_names, plugin_output_is_text
    from archivebox.plugins.output_groups import snapshot_thumbnail_image_paths, snapshot_thumbnail_result

    snapshots_by_hex = {snapshot.id.hex: snapshot for snapshot in snapshots}
    summaries = {snapshot_hex: SnapshotListResults() for snapshot_hex in snapshots_by_hex}
    if not summaries:
        return {}

    card_plugins = get_snapshot_thumbnail_image_names(screenshots_only=True) if images_only else get_snapshot_role_names("thumbnail")
    # File icons open plugin cards, not individual files. Only favicons and
    # thumbnail candidates need a file path on a list page.
    links_output = Q(plugin__in=list(card_plugins)) | Q(
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        plugin__in=get_snapshot_role_names("list_icon"),
    )
    icon_results = Q(status=ArchiveResult.StatusChoices.SUCCEEDED)
    # Avoid copying full manifests into a database sort. Sort the small
    # per-snapshot row references below to preserve first-result selection.
    results = ArchiveResult.objects.order_by()
    page = Q(snapshot_id__in=[obj.id for obj in snapshots_by_hex.values()])
    active = [obj.pk for obj in snapshots_by_hex.values() if grid and obj.status != Snapshot.StatusChoices.SEALED]
    plugin, size, output = "plugin", "output_size", "output_str"
    if images_only and connection.vendor == "sqlite" and connection.get_database_version() >= (3, 43):
        from django_sqlite_backend.base import prepare_list_query

        prepare_list_query(connection)
        # Sealed grids fetch only successful images. Their payloads are
        # always used, so no conditional projection or sibling probe is needed.
        if not grid or active:
            results = results.alias(_list_plugin=_ListPlugin("plugin", Value(grid)))
            plugin = "_list_plugin"
        if not grid:
            size = Case(When(icon_results, then="output_size"), default=Value(0))
            # File piles link to plugin cards. A large text result needn't
            # cross the SQLite/JSON boundary unless it can affect a legacy
            # path, an image, or icon_anchor()'s absolute-path rejection.
            # Keep short values on the straight-through path.
            output = Case(
                When(~icon_results, then=Value("")),
                When(RawSQL("octet_length(output_str) <= 64", (), output_field=BooleanField()), then="output_str"),
                When(links_output, then="output_str"),
                default=RawSQL(
                    """CASE WHEN octet_length(output_files) <= 2 THEN output_str
                            WHEN substr(ltrim(output_str, %s), 1, 1) = '/' THEN output_str
                            ELSE '' END""",
                    (_LinkManifest._whitespace,),
                ),
                output_field=TextField(),
            )
    base_columns = (
        # Ids and manifests as text: the per-row UUID and JSON field
        # converters cost more than the rest of the page's row handling,
        # and most manifests are never decoded (see ListResult.embed_path).
        Cast("id", output_field=CharField()),
        plugin,
        "status",
    )
    if grid:
        image_plugins = (*card_plugins, *get_snapshot_role_names("list_icon"))
        images = icon_results & Q(**{f"{plugin}__in": image_plugins})
        manifest = Cast("output_files", output_field=TextField())
        if active:
            size = Case(When(images, then="output_size"), default=Value(0))
            output = Case(When(images, then="output_str"), default=Value(""), output_field=TextField())
            manifest = Case(When(images, then=manifest), output_field=TextField())
        # The grid has no file piles. Keep every hook for live progress, but
        # sealed cards only use successful screenshots and favicons. Neither
        # needs sibling size deduplication or the saved-output existence scan.
        if connection.vendor == "sqlite":
            # The status index visits every successful hook. Reading plugin
            # from the table can walk megabytes of overflow pages past each
            # output manifest. The existing (snapshot_id, plugin, hook_name)
            # index supplies rowids without touching those table rows.
            rowid = RawSQL("rowid", (), output_field=IntegerField())
            candidates = results.filter(
                Q(plugin__in=image_plugins) | Q(snapshot_id__in=active),
                snapshot_id=OuterRef(OuterRef("pk")),
            ).values_list(rowid, flat=True)
            # Unary + keeps SQLite from choosing a collection-wide status
            # scan over these bounded rowids on mixed active/sealed pages.
            succeeded = RawSQL("+status = %s", (ArchiveResult.StatusChoices.SUCCEEDED,), output_field=BooleanField())
            results = results.alias(_rowid=rowid).filter(
                Q(succeeded) | Q(snapshot_id__in=active),
                _rowid__in=candidates,
            )
        else:
            results = results.filter(page, images | Q(snapshot_id__in=active))
        columns = (
            *base_columns,
            size,
            output,
            manifest,
            Value(False),
        )
    else:
        results = results.filter(page)
        # Keep the small screenshot manifests intact so a later tile in
        # output_str cannot hide the first page from the preview selector.
        path_plugins = [
            name
            for name in set(card_plugins) | set(get_snapshot_role_names("list_icon"))
            if name not in get_snapshot_role_names("primary_preview") and not plugin_output_is_text(name)
        ]
        # A second hook is enough to require the full manifest. Skipping the
        # first index entry avoids reading a sibling row just to compare its id.
        results = results.alias(
            has_sibling_result=Exists(
                ArchiveResult.objects.filter(snapshot_id=OuterRef("snapshot_id"), plugin=OuterRef(plugin))[1:2],
            ),
        )
        columns = (
            *base_columns,
            size,
            output,
            Case(
                When(has_sibling_result=True, then=Cast("output_files", output_field=TextField())),
                # Keep failed siblings above for exact shared-file sizes.
                # Other unsuccessful hooks cannot provide an admin preview.
                *([When(~icon_results, then=Value(None))] if images_only else []),
                # The admin may try another image from the same capture if its
                # primary image is unavailable. These captures have small manifests.
                When(plugin__in=list(card_plugins) if images_only else (), then=Cast("output_files", output_field=TextField())),
                When(links_output & Q(plugin__in=path_plugins), then=_LinkManifest("output_files", "plugin", "output_str", "output_json")),
                When(links_output, then=Cast("output_files", output_field=TextField())),
                default=Value(None),
                output_field=TextField(),
            ),
            Cast(
                # The icon selector only needs truthiness and a distinct NULL
                # for legacy rows. Return that directly from both databases.
                Case(
                    When(icon_results, then=_HasSavedOutput("output_files")),
                    default=Value(False),
                    output_field=BooleanField(null=True),
                ),
                output_field=IntegerField(),
            ),
        )
    # Load only the small candidate records. Unrelated result metadata can
    # include large headers and must not be decoded for every row in the page.
    metadata = Case(When(links_output, then=Cast("output_json", output_field=TextField())), output_field=TextField())
    columns = (*columns, "hook_name", metadata)
    if connection.vendor == "sqlite":
        # sqlite3 releases/reacquires the GIL for every fetched row. A page
        # with thousands of hooks is cheap alone but stalls concurrent request
        # threads at that boundary. Pack one snapshot's rows at a time inside
        # SQLite; the existing snapshot index also supplies the GROUP BY order.
        # Stream groups instead of one page-wide JSON value so a large retained
        # manifest does not multiply the temporary memory for the whole page.
        packed = Aggregate(JSONArray(*columns), function="json_group_array", output_field=JSONField())
        if grid:
            # Grouping by snapshot after the rowid lookup makes SQLite sort
            # entire raw manifests before CASE can discard them. Drive one
            # aggregate per displayed PK instead, within the same SQL statement.
            batch = results.values(_group=Value(1)).annotate(rows=packed).values("rows")
            groups = Snapshot.objects.filter(pk__in=snapshots_by_hex).order_by().values_list("pk", Subquery(batch))
        else:
            groups = results.values("snapshot_id").annotate(rows=packed).values_list("snapshot_id", "rows")
        # The outer group already identifies the snapshot. Avoid encoding,
        # decoding and normalizing the same UUID once per hook (often 80+).
        batches = ((pk.hex, batch) for pk, batch in groups.iterator(chunk_size=1))
    else:
        # A page can have thousands of hooks but only a few dozen parents.
        # Use the same text projection as result IDs to avoid constructing a
        # UUID and a CompactUUID for every repeated PostgreSQL foreign key.
        rows = results.values_list(Cast("snapshot_id", output_field=CharField()), *columns)
        batches = ((row[0].replace("-", ""), (row[1:],)) for row in rows)
    for snapshot_id, batch in batches:
        summary = summaries[snapshot_id]
        for result_id, plugin, status, output_size, output_str, output_files_json, has_saved_output, hook_name, metadata_json in batch:
            if not plugin:
                summary.unnamed_status_counts[status] += 1
                continue
            # PostgreSQL renders uuid as text with dashes; SQLite stores bare hex.
            summary.results.append(
                ListResult(
                    result_id.replace("-", "") if "-" in result_id else result_id,
                    snapshot_id,
                    plugin,
                    status,
                    output_size or 0,
                    output_str,
                    output_files_json,
                    has_saved_output,
                    hook_name,
                    json.loads(metadata_json) if metadata_json else None,
                ),
            )

    for snapshot_hex, summary in summaries.items():
        summary.results.sort(key=attrgetter("plugin", "id"))
        plugin_counts = Counter(result.plugin for result in summary.results)
        for result in summary.results:
            # A single hook uses the stored size and caches its resolved link.
            # Only siblings reuse the parsed map to deduplicate shared files.
            result._retain_output_files = plugin_counts[result.plugin] > 1
        if images_only:
            summary.thumbnail_image_paths = tuple(snapshot_thumbnail_image_paths(reversed(summary.results), screenshots_only=True))
        elif (card_row := snapshot_thumbnail_result(summary.results)) is not None:
            summary.thumbnail_result = _archive_result_from_row(card_row)
            # Card URLs may read result.snapshot; share the page's loaded parent.
            summary.thumbnail_result.snapshot = snapshots_by_hex[snapshot_hex]
    return {snapshot.id: summaries[snapshot_hex] for snapshot_hex, snapshot in snapshots_by_hex.items()}


def _archive_result_from_row(row: ListResult) -> ArchiveResult:
    """Build the deferred ArchiveResult a ``.only()`` query would have loaded.

    Card rendering requires a real ArchiveResult; one per snapshot is cheap.
    """
    values = {
        "id": compact_uuid(row.id),
        "snapshot_id": compact_uuid(row.snapshot_id),
        "plugin": row.plugin,
        "status": row.status,
        "output_size": row.output_size,
        "output_str": row.output_str,
    }
    return ArchiveResult.from_db(
        connection.alias,
        list(values),
        [values.get(model_field.attname, DEFERRED) for model_field in ArchiveResult._meta.concrete_fields],
    )
