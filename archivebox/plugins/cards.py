"""File references for plugin templates."""

from mimetypes import guess_file_type
from urllib.parse import quote


def file_references(snapshot, outputs, context):
    from archivebox.core.templatetags.core_tags import _snapshot_base_url_for_context, _STATIC_URL_SAFE

    # Every file has the same authorized root. Quote the literal path, including
    # any ? or # saved in a filename, before appending a viewer query.
    if not outputs:
        return
    base = _snapshot_base_url_for_context(context, snapshot).rstrip("/")

    for path, info in outputs.items():
        if not isinstance(info, dict) or not path or path.startswith("/") or ".." in path.split("/") or "\\" in path:
            continue
        try:
            size = int(info.get("size", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if size < 0 or str(info.get("size")) == "0":
            continue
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
