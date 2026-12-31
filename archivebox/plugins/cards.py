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
    # any ? or # saved in a filename, before appending a preview query.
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


def has_file_card(folder, filename) -> bool:
    """Return whether the file browser offers a full card for this file."""
    from archivebox.plugins.discovery import get_plugin_catalog, get_plugin_template, get_snapshot_role_names

    # The plugin preview endpoint already limits full templates to the main
    # output. Keep the stock Markdown and plain text renderers for alternate formats.
    if folder in get_snapshot_role_names("files") and get_plugin_template(folder, "full", fallback=False):
        plugin = get_plugin_catalog().get(folder)
        if (
            plugin
            and plugin.manifest.get("snapshot_output_group") == "article_text"
            # Plain text is the main document for text-only readers. Bypassing
            # their previewer also loses the article landmark for screen readers.
            and "text/html" in plugin.manifest.get("output_mimetypes", ())
            and filename.lower().endswith((".md", ".markdown", ".txt"))
        ):
            return False
        return True
    return False


def file_preview_url(folder, filename):
    """Give the browser a complete embed URL, independent of its layout."""
    if has_file_card(folder, filename):
        return f"{quote(filename)}?preview=1&titlebar=0&card={quote(folder, safe='')}"
    return f"{quote(filename)}?preview=1&raw=1"


def file_card_context(snapshot, key, request, hashes):
    """Resolve a named selection or explicit paths for the file browser."""
    from django.http import Http404
    from archivebox.core.list_results_util import snapshot_output_files
    from archivebox.misc.logging_util import printable_filesize
    from archivebox.plugins.discovery import get_snapshot_file_views

    # Match only the authorized snapshot inventory. Paths are never opened here.
    spec = get_snapshot_file_views().get(key) if key else {"layout": "list", "title": "Selected files", "filetypes": ["*"]}
    if not spec:
        raise Http404
    paths = set(request.GET.getlist("browse_path"))
    folders = tuple(path for path in paths if path.endswith("/"))
    [(owner, outputs)] = snapshot_output_files([snapshot], succeeded_only=bool(key))
    matches = []
    for file in file_references(owner, outputs, {"request": request}):
        if paths and file["path"] not in paths and not file["path"].startswith(folders):
            continue
        mime = file["mimetype"]
        path = file["path"].lower()
        for rank, pattern in enumerate(spec["filetypes"]):
            if pattern in (mime, mime.partition("/")[0]) or fnmatchcase(path, pattern):
                matches.append((rank, file))
                break
    if not matches:
        raise Http404
    matches.sort(key=lambda pair: (pair[0], -pair[1]["size"], pair[1]["path"]))
    # Grid grouping can reuse the existing inventory. Never open or
    # digest response bodies to decide what belongs in a browser.
    entries = [
        {
            "name": file["path"],
            "hash": hashes.get(file["path"], {}).get("hash"),
            "mimetype": file["mimetype"],
            "size_bytes": file["size"],
            "size": printable_filesize(file["size"]),
            "preview_url": file["preview_url"] + "&raw=1",
            "raw_url": file["raw_url"],
            "preview_kind": "image" if file["mimetype"].startswith("image/") else "",
            "inline_preview": True,
        }
        for _, file in matches
    ]
    return {
        "request": request,
        "directory": "/",
        "snapshot_page_url": request.path,
        "entries": entries,
        "layout": spec["layout"],
        "initial_file": entries[0]["name"] if spec["layout"] in ("preview", "split") else "",
        # A selection can open directly in preview without an explicit browse_mode.
        # Give it the same document preference as a file opened from a folder.
        "prefer_document": spec["layout"] == "preview",
        "title": spec["title"],
    }
