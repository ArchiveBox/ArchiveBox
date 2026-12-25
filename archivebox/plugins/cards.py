"""File references for plugin templates."""

from fnmatch import fnmatchcase
from mimetypes import guess_file_type
from urllib.parse import quote


def _valid_files(outputs):
    for path, info in outputs.items():
        if not isinstance(info, dict) or not path or path.startswith("/") or ".." in path.split("/") or "\\" in path:
            continue
        try:
            size = int(info.get("size", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if size < 0 or str(info.get("size")) == "0":
            continue
        yield path, info, size


def file_references(snapshot, outputs, context, *, largest_only=False):
    from archivebox.core.templatetags.core_tags import _snapshot_base_url_for_context, _STATIC_URL_SAFE

    if not outputs:
        return
    files = _valid_files(outputs)
    if largest_only:
        # One preview can represent thousands of clips. Choose it before MIME
        # detection and URL quoting, retaining the stable path tie-break.
        largest = min(files, key=lambda item: (-item[2], item[0]), default=None)
        if largest is None:
            return
        files = iter((largest,))
    # Every file has the same authorized root. Quote the literal path, including
    # any ? or # saved in a filename, before appending a viewer query.
    base = _snapshot_base_url_for_context(context, snapshot).rstrip("/")
    for path, info, size in files:
        mime = str(info.get("mimetype") or "").partition(";")[0].lower().strip()
        if mime in ("", "application/octet-stream"):
            mime = guess_file_type(path)[0] or mime
        url = f"{base}/{quote(path, safe=_STATIC_URL_SAFE)}"
        yield {
            **info,
            "path": path,
            "name": path.rsplit("/", 1)[-1],
            "size": size,
            "mimetype": mime,
            "snapshot_id": snapshot.pk,
            "url": url,
            "raw_url": url if context.get("STATIC_EXPORT") else url + "?raw=1",
            "preview_url": url if context.get("STATIC_EXPORT") else url + "?preview=1",
        }


def file_views(files):
    """Project a snapshot inventory into overlapping lists, without reopening any outputs."""
    from archivebox.plugins.discovery import get_snapshot_file_views

    views = {}
    for key, spec in get_snapshot_file_views().items():
        matches = []
        for file in files:
            mime = file["mimetype"]
            path = file["path"].lower()
            for rank, pattern in enumerate(spec["filetypes"]):
                if pattern in (mime, mime.partition("/")[0]) or fnmatchcase(path, pattern):
                    matches.append((rank, file))
                    break
        if matches:
            # Prefer the first matching format, then the most substantial file.
            # An explicit URL selection always wins over this initial choice.
            matches.sort(key=lambda pair: (pair[0], -pair[1]["size"], pair[1]["path"]))
            views[key] = {**spec, "files": [file for _, file in matches]}
    return views


def file_view_links(snapshot, outputs, context):
    """Keep specialized grids and direct links. Only replace the card's full preview."""
    from archivebox.plugins.discovery import get_file_preview_providers, get_plugin_template, get_snapshot_role_names
    from archivebox.plugins.output_groups import output_group_for_plugin

    views = file_views(list(file_references(snapshot, outputs, context)))
    links = {}
    providers = tuple(get_file_preview_providers())
    # A capture can itself be a browser with custom filtering, source URLs
    # or OCR comparisons. Its primary file is only a representative example.
    own_viewers = {
        plugin
        for plugin in {info.get("plugin") for info in outputs.values()}
        if plugin
        and (
            output_group_for_plugin(plugin) == "html"
            or get_plugin_template(plugin, "directory_grid", fallback=False)
            # Files can group a primary preview with unrelated images or
            # individual pages. Its card needs the viewer that assembles it.
            or (plugin in get_snapshot_role_names("primary_preview") and get_plugin_template(plugin, "full", fallback=False))
        )
    }
    for key, view in views.items():
        layout = view["layout"]
        for file in view["files"]:
            if file.get("plugin") in own_viewers:
                continue
            # A standalone document can have its own semantic markup and
            # replay rewriting. Native PDFs still need the file browser's
            # layout controls even when there is only one page capture.
            if (
                layout == "preview"
                and file["mimetype"] != "application/pdf"
                and len(view["files"]) == 1
                and file.get("plugin")
                and get_plugin_template(file["plugin"], "full", fallback=False)
            ):
                continue
            path = file["path"]
            # A specific preview wins over a broad gallery. Archive containers
            # keep their own viewer (e.g. a repository ZIP and its README).
            if layout == "preview" or (layout == "grid" and path not in links):
                links[path] = {"card": key, "layout": layout, "file": path}
            # A downloads manifest points at its sibling files, never at the
            # JSON itself. Start at an actual model when its renderer exists.
            if "/files/" in path:
                manifest = path.partition("/files/")[0] + "/downloads.json"
                if layout == "preview" and path.lower().endswith(providers):
                    if links.get(manifest, {}).get("layout") != "preview":
                        links[manifest] = links[path]
                elif layout == "list" and not (file.get("plugin") and get_plugin_template(file["plugin"], "full", fallback=False)):
                    # A generic download list must not replace the plugin's
                    # own interactive viewer for its manifest.
                    links.setdefault(manifest, {"card": key, "layout": layout})
    return links
