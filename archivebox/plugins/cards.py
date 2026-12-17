"""Project an authorized inventory into cards without creating capture records."""

from collections import Counter
from fnmatch import fnmatchcase
from mimetypes import guess_file_type
from pathlib import PurePosixPath
from urllib.parse import quote

from django.template import Context, Engine
from django.http import Http404

from archivebox.plugins.discovery import snapshot_cards, get_plugin_template, plugin_module, get_file_preview_providers
from archivebox.plugins.output_groups import output_group_for_plugin
from archivebox.search.language import FILETYPE_EXTENSIONS


def inventory(snapshot, *, resolved=None):
    """Only successful outputs from this snapshot can contribute live previews."""
    results = snapshot.__dict__.get("_admin_archiveresults")
    if results is None:
        results = snapshot.archiveresult_set.filter(status="succeeded").only(
            "snapshot_id",
            "plugin",
            "status",
            "output_files",
            "modified_at",
        )
        if resolved is not None:
            # The primary output already passed the successful-result lookup.
            # Reuse the exact manifest that resolved the path on this request.
            results = [resolved, *results.exclude(pk=resolved.pk)]
    files = {}
    for result in results:
        if result is not resolved and result.status != "succeeded":
            continue
        manifest = result.__dict__.get("_render_output_file_map")
        if manifest is None:
            manifest = result._replay_file_map(result.output_files)
        for key, metadata in manifest.items():
            if path := result.output_file_path(key, output_file_map=manifest):
                files[path] = {**metadata, "plugin": result.plugin}
    # Equal sizes can hint at duplicates but cannot establish identity.
    # Only consult the saved inventory for collisions on sealed snapshots.
    # It can annotate an authorized path, never supply additional live files.
    if snapshot.status == snapshot.StatusChoices.SEALED:
        counts = Counter(size for info in files.values() if isinstance(size := info.get("size"), int) and size > 0)
        for path, info in files.items():
            size = info.get("size")
            if isinstance(size, int) and counts[size] > 1 and not info.get("sha256"):
                saved = snapshot.hashes_index.get(path, {})
                if saved.get("size") == size and saved.get("hash"):
                    info["sha256"] = saved["hash"]
    return files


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


def specificity(path, mime, types):
    """Prefer an exact MIME or longest compound suffix to a broad search category."""
    path = path.lower()
    score = 0
    for kind in types:
        if kind.startswith(".") and path.endswith(kind):
            score = max(score, len(kind) + 1)
        elif kind == mime or ("*" in kind and (fnmatchcase(mime, kind) or fnmatchcase(path, kind) or fnmatchcase("/" + path, kind))):
            score = max(score, 2)
        elif mime.startswith(kind + "/") or path.endswith(tuple(FILETYPE_EXTENSIONS.get(kind, ()))):
            score = max(score, 1)
    return score


def selection(name, references, path=None):
    owner, types = snapshot_cards()[name]
    files = references if types is None else [file for file in references if specificity(file["path"], file["mimetype"], types)]
    if files and types and (models := plugin_module(owner, "models")) and hasattr(models, "select_files"):
        # A viewer may rank or consolidate its own inputs. Always resolve an
        # explicit file against the original matches so deep links still work.
        ranked = models.select_files(files)
        if not path or any(item["path"] == path for item in ranked):
            files = ranked
    if not files and types:
        return None
    selected = next((file for file in files if file["path"] == path), None) if path else next(iter(files), None)
    if path and not selected:
        return None
    return {"card": name, "file": selected, "files": files, "all_files": references}


def full_matches(path, mime=""):
    """The link builder and preview endpoint must agree on which files have viewers."""
    return {
        key: score
        for key, (_, types) in snapshot_cards().items()
        if types and (score := specificity(path, mime, types)) and get_plugin_template(key, "full", False)
    }


def full_card(snapshot, path, context, name=None, *, result=None):
    """Select on the server again. A card query parameter is never file authority."""
    requested = name is not None
    cards = snapshot_cards()
    if requested and name in cards and not cards[name][1]:
        if result is not None and name == result.plugin:
            return {}
        raise Http404
    if requested and name not in cards:
        raise Http404
    outputs = None
    if not requested:
        # The replay path resolver already loaded a matching manifest. Avoid
        # reading every other capture merely to classify an ordinary preview.
        if result is not None:
            manifest = result.output_file_map()
            info = manifest.get(path) or manifest.get(path.removeprefix(result.plugin + "/")) or {}
        else:
            outputs = inventory(snapshot)
            info = outputs.get(path, {})
        mime = str(info.get("mimetype") or "").partition(";")[0].lower().strip()
        scores = full_matches(path, mime)
        # A specific document template can supply its own rendering of
        # content.md etc. Explicit card links still open the aggregate.
        if result and result.plugin in cards and cards[result.plugin][1] is None:
            main = result.embed_path_db()
            if main and PurePosixPath(path).with_suffix("") == PurePosixPath(main).with_suffix(""):
                return {}
        best = max(scores.values(), default=0)
        winners = [key for key, score in scores.items() if score == best]
        if len(winners) != 1:
            return {}
        name = winners[0]
    if outputs is None:
        outputs = inventory(snapshot, resolved=result)
    references = sorted(file_references(snapshot, outputs, context), key=lambda file: (-file["size"], file["path"]))
    selected = selection(name, references, path)
    if not selected:
        if requested:
            raise Http404
        return {}
    return selected


def matching_cards(snapshot, outputs, existing, context):
    """Render template fragments once per distinct card, never per capture or file."""
    from archivebox.core.templatetags.core_tags import _compiled_plugin_template, _version_card_url

    references = sorted(file_references(snapshot, outputs, context), key=lambda file: (-file["size"], file["path"]))
    revisions = {
        result.plugin: result.modified_at
        for result in sorted(snapshot.__dict__.get("_admin_archiveresults", ()), key=lambda result: result.modified_at)
        if result.status == "succeeded"
    }
    for name, (owner, types) in snapshot_cards().items():
        if types is None and name in existing:
            continue
        chosen = selection(name, references)
        if chosen is None:
            continue
        file = chosen["file"]
        modified = max((revisions[item["plugin"]] for item in chosen["files"] if item.get("plugin") in revisions), default=None)
        if modified and file and types and not context.get("STATIC_EXPORT"):
            # The thumbnail and full view must agree after a recapture.
            chosen["file"] = {**file, "preview_url": _version_card_url({"card_modified_at": modified}, snapshot, file["preview_url"])}
        source = get_plugin_template(name, "card", False)
        rendered = _compiled_plugin_template(Engine.get_default(), source).render(
            Context(
                {
                    **context,
                    **chosen,
                    "snapshot": snapshot,
                    "plugin": owner,
                    "output_path": file["url"] if file and types else "",
                    "output_path_raw": file["path"] if file and types else "",
                },
            ),
        )
        if not rendered.strip():
            continue
        full = bool(get_plugin_template(name, "full", False))
        path = file["path"] if file and (types or full) else ""
        preview = full or PurePosixPath(path).suffix.lower() in get_file_preview_providers()
        group = output_group_for_plugin(name)
        if types and file and group == "other" and name != owner:
            mime = file["mimetype"]
            if mime in ("text/html", "application/xhtml+xml"):
                group = "html"
            elif mime.startswith(("video/", "audio/")):
                group = "embedded_media"
        yield {
            "name": name,
            "path": path,
            "size": 0,
            "modified_at": modified,
            "sources": sorted({item["plugin"] for item in chosen["files"] if item.get("plugin")}) if types else [],
            "result": None,
            "fragment": rendered,
            "folder_path": str(PurePosixPath(path).parent) if "/" in path else "",
            "output_group": group,
            "output_order": 1000 if group == "html" else 0,
            "full": full,
            "direct_preview_path": path,
            "preview_query": f"preview=1&card={name}" if preview else f"card={name}",
        }
