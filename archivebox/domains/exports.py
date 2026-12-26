"""On-demand portable exports of native crawl snapshots, without export state."""

import html
import json
import os
import posixpath
import re
import time
import shutil
import zipfile
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from archivebox.config.common import get_config
from archivebox.storage.backends import archive_storage, restore_snapshot
from archivebox.core.models import ArchiveResult, Snapshot
from django.template.defaultfilters import filesizeformat
from django.db.models import Prefetch
from abx_plugins.plugins.base.html import Resources
from archivebox.plugins.discovery import (
    get_file_preview_providers,
    get_snapshot_replay_asset_providers,
    get_snapshot_role_paths,
    read_replay_assets,
    rewrite_plugin_replay_document,
)
from archivebox.misc.serve_static import (
    rewrite_navigation_links,
)

from .wacz import write_site_wacz


CSS_URL = re.compile(r"(?:url\(\s*|@import\s+)[\"']?([^\s\"'()]+)", re.IGNORECASE)


class ExportLimitExceeded(ValueError):
    """A whole snapshot needs a smaller part or exceeds the archive budget."""


def captured_pages(snapshots):
    """Use the same saved HTML preference as original-domain replay."""
    pages = []
    seen = set()
    for snapshot in snapshots:
        key = urlsplit(snapshot.url)._replace(scheme="", fragment="").geturl()
        if key in seen:
            continue
        results = list(snapshot.archiveresult_set.all())
        root = snapshot.output_dir.resolve()
        for path in get_snapshot_role_paths(snapshot, results, "html_replay"):
            source = (root / path).resolve()
            if source.is_relative_to(root) and source.is_file() and source.suffix.lower() in {".html", ".htm"}:
                pages.append((snapshot.pk, snapshot.url, root, source.relative_to(root).as_posix(), key))
                seen.add(key)
                break
    return pages


def _write_page(destination, snapshot_id, page_url, root, path, links, report_bytes):
    prefix = f"pages/{snapshot_id}/"
    pending = [path]
    written = set()
    asset_roots = [root / Path(path).parts[0], root / "responses"]
    while pending:
        relative = pending.pop()
        if relative in written:
            continue
        source = (root / relative).resolve()
        if not source.is_relative_to(root) or not source.is_file():
            continue
        written.add(relative)
        target = destination / prefix / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        resources = []
        if source.suffix.lower() in {".html", ".htm", ".css"}:
            # Reserve the source bytes before reading: capped exports must reject
            # an oversized document without first allocating the entire file.
            source_size = source.stat().st_size
            report_bytes(source_size)
            text = source.read_bytes().decode("utf-8", errors="surrogateescape")
            if source.suffix.lower() == ".css":
                text, _ = rewrite_plugin_replay_document(text, snapshot_root=root, rel_path=relative, content_type="text/css")
                resources = CSS_URL.findall(text)
            else:
                text, _ = rewrite_plugin_replay_document(
                    text,
                    snapshot_root=root,
                    rel_path=relative,
                    content_type="text/html",
                    page_url=page_url,
                )
                parsed = Resources(text)
                parsed.feed(text)
                resources = [value for _, _, value in parsed.spans] + CSS_URL.findall(text)
                navigation = Resources(text, navigation=True)
                navigation.feed(text)
                base = urljoin(page_url, navigation.base_href or "")
                keys = {urlsplit(urljoin(base, href))._replace(scheme="", fragment="").geturl() for _, _, href in navigation.spans}
                targets = {key: posixpath.relpath(links[key], posixpath.dirname(prefix + relative)) for key in keys if key in links}
                script = posixpath.relpath("archivebox-links.js", posixpath.dirname(prefix + relative))
                text, _ = rewrite_navigation_links(text, page_url, targets, asset_base="./", external_links_script=script)
            content = text.encode("utf-8", errors="surrogateescape")
            report_bytes(len(content) - source_size)
            target.write_bytes(content)
        else:
            with source.open("rb") as original, target.open("xb") as exported:
                while chunk := original.read(1024 * 1024):
                    report_bytes(len(chunk))
                    exported.write(chunk)
        # Stay within the selected output and captured responses, excluding
        # browser profiles, native collection metadata and process logs.
        for resource in resources:
            parsed_url = urlsplit(html.unescape(resource).strip("\"'"))
            if parsed_url.scheme or parsed_url.netloc or not parsed_url.path or parsed_url.path.startswith("/"):
                continue
            candidate = (source.parent / unquote(parsed_url.path)).resolve()
            if any(candidate.is_relative_to(asset_root) for asset_root in asset_roots) and candidate.suffix.lower() not in {".log", ".pid"}:
                pending.append(candidate.relative_to(root).as_posix())


def _snapshot_files(root):
    from archivebox.core.collection_dedupe import permitted_shared_file

    # Discovery and copying must select the same files: collection-wide size
    # metadata includes other export formats and cannot enforce this limit.
    for current, directories, filenames in os.walk(root):
        # In-place HTML indexes may already have generated viewers. Rebuild
        # them against this export's files and links, never copy stale ones.
        if Path(current) == root and "_archivebox" in directories:
            directories.remove("_archivebox")
        directories.sort()
        for filename in sorted(filenames):
            source = Path(current) / filename
            if source.parent == root and filename in {"index.html", "index.json", "index.jsonl"}:
                continue
            resolved = source.resolve()
            if (resolved.is_relative_to(root) or permitted_shared_file(root, source, resolved)) and source.is_file():
                yield source


def _check_public_selection(ids):
    # A permission edit can happen while files are being staged. Check the
    # selection before copying and again before publishing the finished export.
    if Snapshot.objects.filter(pk__in=ids, permissions="public").count() != len(ids):
        raise ValueError("The selected snapshots changed. Start a new export.")


def write_static_site(destination, snapshots, *, title, progress, max_bytes=0, public_only=False):
    sources = []

    def remember_sources():
        # Replay selection needs prefetched results only for the current batch.
        # Retain paths, not ORM rows and their output manifests, for later passes.
        discovered_bytes = 0
        reported_at = 0.0
        for snapshot in snapshots:
            root = snapshot.output_dir.resolve()
            if max_bytes:
                # Reject while discovering actual selected artifacts, before
                # loading more snapshot batches or copying gigabytes of files.
                # The later write checks still cover growth and rewritten HTML.
                for source in _snapshot_files(root):
                    discovered_bytes += source.stat().st_size
                    if discovered_bytes > max_bytes:
                        raise ExportLimitExceeded(
                            f"Static HTML export exceeds the {filesizeformat(max_bytes)} ({max_bytes} bytes) limit.",
                        )
                    now = time.monotonic()
                    if now - reported_at >= 1:
                        progress({"total_bytes": discovered_bytes})
                        reported_at = now
            sources.append((snapshot.pk, root, Path(snapshot.static_archive_path)))
            yield snapshot

    pages = captured_pages(remember_sources())
    if not sources:
        raise ValueError("No snapshots match these filters.")
    archive_paths = {snapshot_id: relative_root for snapshot_id, _, relative_root in sources}
    if public_only:
        _check_public_selection(archive_paths)
    links = {key: f"pages/{snapshot_id}/{path}" for snapshot_id, _, _, path, key in pages}
    (destination / "archivebox-links.js").write_text(
        "globalThis.__archiveboxExport={links:"
        + json.dumps(links).replace("<", "\\u003c")
        + ",base:new URL('.',document.currentScript.src).href};",
    )
    size = 0
    reported_at = 0.0
    completed = 0

    def report_bytes(count):
        nonlocal size, reported_at
        if max_bytes and size + count > max_bytes:
            raise ExportLimitExceeded(f"Static HTML export exceeds the {filesizeformat(max_bytes)} ({max_bytes} bytes) limit.")
        size += count
        now = time.monotonic()
        if now - reported_at >= 1:
            progress({"pages": completed, "total_pages": len(sources), "bytes": size})
            reported_at = now

    providers = tuple(get_snapshot_replay_asset_providers())
    file_players = get_file_preview_providers()
    player_files = {}
    asset_cache = {}
    for index, (snapshot_id, root, relative_root) in enumerate(sources):
        if relative_root.is_absolute() or ".." in relative_root.parts:
            raise ValueError("Snapshot files must be inside the collection archive.")
        target_root = destination / relative_root
        target_root.mkdir(parents=True, exist_ok=True)
        player_files[snapshot_id] = {}
        matched = {}
        # Include complete saved plugin output trees, including Git dotfiles.
        # Materialize approved shared files even when their source snapshot
        # was omitted from the export. An offline reader has no collection.
        for source in _snapshot_files(root):
            relative = source.relative_to(root)
            target = target_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as original, target.open("xb") as copied:
                while chunk := original.read(1024 * 1024):
                    report_bytes(len(chunk))
                    copied.write(chunk)
            path = relative.as_posix()
            if provider := file_players.get(source.suffix.lower()):
                player_files[snapshot_id][path] = provider
                continue
            # OutputManifest omits shell scripts and logs as potential hook
            # metadata. A saved source file still needs a portable text viewer.
            # Use this existing copy pass and leave plugin-specific players first.
            if (
                source.suffix.lower() in {".sh", ".log"}
                and ".hooks" not in relative.parts
                and not path.endswith((".stdout.log", ".stderr.log"))
            ):
                player_files[snapshot_id][path] = ""
            for provider, matches, paths in providers:
                if matches(path):
                    player_files[snapshot_id][path] = provider
                    if paths:
                        matched[provider] = paths
                    break
        for provider, paths in matched.items():
            if provider not in asset_cache:
                asset_cache[provider] = read_replay_assets(get_config(), provider, paths)
            for name, data in asset_cache[provider].items():
                target = target_root / "_archivebox" / "viewers" / provider / name
                target.parent.mkdir(parents=True, exist_ok=True)
                report_bytes(len(data))
                with target.open("xb") as asset:
                    asset.write(data)
        completed = index + 1
        progress({"pages": completed, "total_pages": len(sources), "bytes": size})

    previews = {}
    for snapshot_id, page_url, root, path, key in pages:
        _write_page(destination, snapshot_id, page_url, root, path, links, report_bytes)
        previews[str(snapshot_id)] = {path: posixpath.relpath(links[key], archive_paths[snapshot_id])}

    # The collection index and details are the same renderers used by the CLI
    # and live snapshot UI; only their destination and relative URLs differ.
    queryset = (
        Snapshot.objects.filter(pk__in=archive_paths)
        .select_related("crawl__created_by")
        .prefetch_related("tags", Prefetch("archiveresult_set", queryset=ArchiveResult.objects.with_files()))
    )
    if public_only:
        queryset = queryset.filter(permissions="public")
    (destination / "index.html").write_text(
        queryset.to_html(
            out_dir=destination,
            preview_paths=previews,
            player_files=player_files,
            snapshot_order=archive_paths,
            public_only=public_only,
        ),
    )
    (destination / "pages.json").write_text(json.dumps([{"url": page_url, "path": links[key]} for _, page_url, _, _, key in pages]))
    final_size = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
    report_bytes(final_size - size)
    progress({"pages": len(sources), "total_pages": len(sources), "bytes": final_size})
    return len(sources)


def write_wacz_site(destination, snapshots, *, title, progress, max_bytes=0, pending=None, remaining=None):
    recordings = []
    snapshot_ids = {}
    recording_urls = {}
    seen = set()
    reported_at = 0.0
    for snapshot in snapshots:
        results = list(snapshot.archiveresult_set.all())
        root = snapshot.output_dir.resolve()
        for result in results:
            if result.status != ArchiveResult.StatusChoices.SUCCEEDED:
                continue
            # Native output metadata is sufficient. Scanning every saved file
            # or loading hashes.json would traverse unrelated media outputs.
            relative = result.embed_path_db()
            if not relative or not relative.lower().endswith(".wacz"):
                continue
            path = (root / relative).resolve()
            if not path.is_relative_to(root) or path.suffix.lower() != ".wacz":
                continue
            if pending is not None and str(path) not in pending:
                continue
            # Only recorder outputs selected for this part belong in a WACZ.
            # Other plugin directories may hold many gigabytes of media.
            if not path.is_file():
                storage = archive_storage()
                name = (snapshot.output_dir / relative).relative_to(storage.location).as_posix()
                try:
                    storage.restore(name)
                except FileNotFoundError:
                    continue
            if path.is_file():
                if path not in seen:
                    # Discover the full authorized selection: a later small
                    # recording can fit even when an earlier large one cannot.
                    # The writer budgets complete recordings plus ZIP metadata.
                    now = time.monotonic()
                    if now - reported_at >= 1:
                        progress({})
                        reported_at = now
                    recordings.append(path)
                    snapshot_ids[path] = str(snapshot.pk)
                    recording_urls[path] = snapshot.url
                    seen.add(path)
    with (destination / "site.wacz").open("xb") as output:
        if pending is not None and seen != {Path(path) for path in pending}:
            raise ValueError("The remaining recordings changed. Start a new export.")
        count = write_site_wacz(
            output,
            recordings,
            title=title,
            main_url="",
            recording_urls=recording_urls,
            progress=progress,
            max_bytes=max_bytes,
            remaining=remaining,
            snapshot_ids=snapshot_ids,
        )
    return count


def export_snapshots_to_directory(
    queryset,
    *,
    destination,
    format,
    max_bytes=None,
    progress=None,
    title="Snapshots",
    pending=None,
    remaining=None,
    snapshot_ids=None,
    public_only=False,
):
    from archivebox.core.exports import MAX_ARCHIVE_BYTES, selection_digest
    from .export_service import FORMATS

    if format not in FORMATS:
        raise ValueError("Select an archive export format.")
    if format in {"html_zip", "wacz"}:
        max_bytes = min(max_bytes, MAX_ARCHIVE_BYTES) if max_bytes and max_bytes > 0 else MAX_ARCHIVE_BYTES
    max_bytes = max_bytes or 0
    destination = Path(destination)
    if not destination.is_absolute():
        raise ValueError("Export destination must be an absolute path.")
    state = {"destination": str(destination), "format": format, "bytes": 0}
    consumed_ids = []

    def report(update):
        if max_bytes and max(update.get("bytes", 0), update.get("total_bytes", 0)) > max_bytes:
            raise ValueError(f"Export exceeds the {filesizeformat(max_bytes)} ({max_bytes} bytes) limit.")
        state.update(update)
        if progress:
            progress(dict(state))

    def snapshots():
        # Each batch is materialized before touching saved files; no open DB cursor
        # spans filesystem work. Slicing retains native CLI ordering and limits.
        offset = 0
        # Stored paths depend on the crawl owner. Load those relations once with
        # each batch instead of querying Crawl and User separately for every page.
        while True:
            selected = (
                queryset.filter(pk__in=snapshot_ids[offset : offset + 100]) if snapshot_ids is not None else queryset[offset : offset + 100]
            )
            batch = list(
                selected.select_related("crawl__created_by").prefetch_related(
                    Prefetch("archiveresult_set", queryset=ArchiveResult.objects.with_files()),
                ),
            )
            if snapshot_ids is not None and len(batch) != len(snapshot_ids[offset : offset + 100]):
                raise ValueError("The selected snapshots changed. Start a new export.")
            if not batch:
                break
            if public_only:
                _check_public_selection([item.pk for item in batch])
            if snapshot_ids is not None:
                order = {pk: index for index, pk in enumerate(snapshot_ids[offset : offset + 100])}
                batch.sort(key=lambda snapshot: order[str(snapshot.pk)])
            # Prefer directly saved pages without a collection-wide SQL sort or
            # parent lookups. Stable sorting retains the query order in each group.
            batch.sort(key=lambda snapshot: snapshot.parent_snapshot_id is not None)
            consumed_ids.extend(snapshot.pk for snapshot in batch)
            # ID and folder selections need the same descriptive filename as
            # domain exports, without a separate query or filesystem scan.
            for snapshot in batch:
                if format != "wacz":
                    restore_snapshot(snapshot)
                domain = urlsplit(snapshot.url).hostname or "snapshots"
                state.setdefault("domain", domain)
                if state["domain"] != domain:
                    state["domain"] = "snapshots"
            yield from batch
            offset += len(batch)

    destination.mkdir(parents=True, exist_ok=False)
    archive_file = destination / ("site.zip" if format == "html_zip" else "site.wacz")
    try:
        report({})
        if format in {"html", "html_zip"}:
            write_static_site(destination, snapshots(), title=title, progress=report, max_bytes=max_bytes, public_only=public_only)
        else:
            write_wacz_site(
                destination,
                snapshots(),
                title=title,
                progress=report,
                max_bytes=max_bytes,
                pending=pending,
                remaining=remaining,
            )
        if format == "html_zip":
            with zipfile.ZipFile(archive_file, "x", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as bundle:
                for item in destination.rglob("*"):
                    if item.is_file() and item != archive_file:
                        bundle.write(item, item.relative_to(destination).as_posix())
            if max_bytes and archive_file.stat().st_size > max_bytes:
                raise ExportLimitExceeded(f"Export ZIP exceeds the {filesizeformat(max_bytes)} ({max_bytes} bytes) limit.")
            for item in destination.iterdir():
                if item != archive_file:
                    shutil.rmtree(item) if item.is_dir() else item.unlink()
        if archive_file.is_file() and max_bytes and archive_file.stat().st_size > max_bytes:
            raise ValueError(f"Export archive exceeds the {filesizeformat(max_bytes)} ({max_bytes} bytes) limit.")
        if public_only:
            _check_public_selection(consumed_ids)
        report(
            {
                "complete": True,
                "selection_digest": selection_digest(consumed_ids),
                **({"bytes": archive_file.stat().st_size} if archive_file.is_file() else {}),
            },
        )
        return state
    except Exception as error:
        if public_only or format in {"html_zip", "wacz"}:
            # This directory was created exclusively for this export above.
            # Failed downloads must not strand their copied staging trees.
            shutil.rmtree(destination)
        report({"error": str(error), "complete": False})
        raise


def export_snapshot_part(
    queryset,
    *,
    destination,
    format,
    max_bytes=None,
    progress=None,
    title="Snapshots",
    previous=None,
    public_only=False,
):
    """Export one independent archive; keep continuation beside its saved output.

    Waiting for the user's next click must consume neither a worker nor a queue
    slot. A small file freezes the remaining selection without database state.
    Completed parts are never reopened or deleted when a later part is stopped.
    """
    from archivebox.core.exports import MAX_ARCHIVE_BYTES

    max_bytes = min(max_bytes or MAX_ARCHIVE_BYTES, MAX_ARCHIVE_BYTES)
    destination = Path(destination)
    previous_selection = json.loads((Path(previous) / "selection.json").read_text()) if previous else {}
    ids = previous_selection.get("remaining_ids") if previous else [str(pk) for pk in queryset.values_list("pk", flat=True)]
    part = previous_selection.get("part", 0) + 1
    if not ids:
        raise ValueError("No snapshots remain to export.")
    if previous:
        # Recheck access on every part. A saved selection never grants access
        # after a folder, snapshot permission, or requesting account changes.
        allowed = {str(pk) for pk in queryset.values_list("pk", flat=True).iterator(chunk_size=1000)}
        if not set(ids).issubset(allowed):
            raise ValueError("The remaining selection changed. Start a new export.")
    remaining = []
    selected = ids
    if format == "html_zip":
        # Bound discovery before copying. Rewritten HTML and bundled players
        # are measured by the existing writer below, not guessed from DB sizes.
        selected = []
        size = 0
        for offset in range(0, len(ids), 100):
            rows = {
                str(row.pk): row for row in Snapshot.objects.filter(pk__in=ids[offset : offset + 100]).select_related("crawl__created_by")
            }
            for pk in ids[offset : offset + 100]:
                snapshot_size = sum(path.stat().st_size for path in _snapshot_files(rows[pk].output_dir.resolve()))
                if selected and size + snapshot_size > max_bytes:
                    break
                selected.append(pk)
                size += snapshot_size
                if progress:
                    progress(
                        {
                            "destination": str(destination),
                            "format": format,
                            "part": part,
                            "bytes": 0,
                            "remaining": len(ids) - len(selected),
                        },
                    )
                if size > max_bytes:
                    break
            if len(selected) < offset + len(rows) or size >= max_bytes:
                break

    def report(state):
        if progress:
            progress({**state, "part": part, "remaining": state.get("remaining", len(ids) - len(selected))})

    while True:
        try:
            result = export_snapshots_to_directory(
                queryset,
                destination=destination,
                format=format,
                max_bytes=max_bytes,
                snapshot_ids=selected,
                public_only=public_only,
                progress=report,
                title=title,
                pending=set(previous_selection["recordings"]) if previous and format == "wacz" else None,
                remaining=remaining if format == "wacz" else None,
            )
            break
        except ExportLimitExceeded:
            if len(selected) <= 1:
                raise
            # A static page includes rewritten replay copies and player assets.
            # If those push a part over budget, halve this candidate prefix and
            # defer the rest. Only the exact size-limit exception permits this;
            # unreadable or corrupt saved files must still fail the export.
            selected = selected[: max(1, len(selected) // 2)]
    rest = ids if format == "wacz" and remaining else ids[len(selected) :] if format == "html_zip" else []
    selection = {"part": part, "ids": selected, "remaining_ids": rest, "recordings": remaining}
    (destination / "selection.json").write_text(json.dumps(selection))
    # Use saved sizes for the estimate instead of walking the entire collection
    # before offering cancellation. Whole recordings and rewritten ZIP assets
    # can change how many parts fit; only completed downloads have exact sizes.
    if format == "wacz":
        remaining_bytes = sum(Path(path).stat().st_size for path in remaining)
    else:
        remaining_ids = set(rest)
        remaining_bytes = sum(size or 0 for pk, size in queryset.values_list("pk", "output_size").iterator() if str(pk) in remaining_ids)
    remaining_count = len(remaining) if format == "wacz" else len(rest)
    result.update(
        part=part,
        max_bytes=max_bytes,
        remaining=remaining_count,
        remaining_parts=max(1, (remaining_bytes + max_bytes - 1) // max_bytes) if remaining_count else 0,
    )
    report(result)
    return result
