import base64
import hashlib
import mimetypes
import os
import re
from datetime import UTC
from functools import lru_cache
from html import unescape
from pathlib import Path
from urllib.parse import quote

from archivebox.config import CONSTANTS
from archivebox.config.common import get_config
from archivebox.core.models import Folder
from archivebox.core.templatetags.core_tags import (
    _IMAGE_PREVIEW_EXTS,
    _STATIC_URL_SAFE,
    _TEXT_PREVIEW_EXTS,
    CARD_TITLEBAR_SCRIPT,
    card_document,
    render_plugin_card_document,
    render_plugin_full_document,
)
from archivebox.misc.system import atomic_write
from archivebox.misc.util import to_json
from archivebox.plugins.discovery import (
    add_document_metadata,
    get_file_previewer,
    get_plugin_catalog,
    get_plugin_name,
    get_plugin_template,
    get_snapshot_role_names,
    plugin_has_custom_full_response,
    plugin_module,
)
from django import template
from django.utils.html import escape


def write_static_ui_assets(export_root):
    """Bundle the shared UI stylesheet and fonts with portable HTML."""
    import shutil

    from django.contrib.staticfiles import finders

    stylesheet_path = finders.find("typography.css")
    if not stylesheet_path:
        raise FileNotFoundError("typography.css")
    stylesheet = Path(stylesheet_path)
    fonts = stylesheet.parent / "fonts" / "open-sans"
    target = Path(export_root) / "_archivebox" / "ui"
    # Stable assets are shared by every detail page in this export.
    if (target / "typography.css").is_file() and (target / "fonts/open-sans/font.css").is_file():
        if (target / "typography.css").read_bytes() == stylesheet.read_bytes() and (target / "fonts/open-sans/font.css").read_bytes() == (
            fonts / "font.css"
        ).read_bytes():
            return
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stylesheet, target / "typography.css")
    shutil.copytree(fonts, target / "fonts/open-sans", dirs_exist_ok=True)


def write_static_plugin_previews(context, *, player_files: dict[str, str] | None = None):
    """Materialize existing output previews beside unchanged saved files."""
    import zipfile

    from archivebox.misc.serve_static import (
        _render_directory_index,
        _render_image_preview_document,
        _render_markdown_document,
        _render_text_preview_document,
        _resolve_contained_path,
    )
    from archivebox.plugins.cards import has_file_card
    from archivebox.plugins.discovery import render_plugin_file_preview, render_plugin_full_response
    from django.template.loader import render_to_string
    from django_streaming_zip import iter_visible_files, safe_zip_stem

    snapshot = context["snapshot"]
    directory = Path(context["STATIC_EXPORT_DIR"])
    previews = context["STATIC_PREVIEW_PATHS"]
    pages = previews.copy()
    generated = directory / "_archivebox"
    if generated.is_symlink():
        raise ValueError("Invalid snapshot preview directory")
    generated.mkdir(exist_ok=True)
    in_place = "STATIC_EXPORT_ROOT" not in context

    def open_viewer(name):
        if in_place:
            # Replace previous generated pages without following links or
            # modifying any other snapshot that shares an inode.
            from atomicwrites import atomic_write

            return atomic_write(generated / name, mode="wb", overwrite=True)
        return (generated / name).open("xb")

    def save(path, document, kind):
        from django.templatetags.static import static

        document = add_document_metadata(document, snapshot.url)
        base = re.search(r'<base href="([^"]+)"', document)
        document_base = (generated / unescape(base[1])).resolve() if base else generated
        stylesheet = Path(context.get("STATIC_EXPORT_ROOT", CONSTANTS.DATA_DIR)) / "_archivebox/ui/typography.css"
        font_url = quote(os.path.relpath(stylesheet, document_base), safe=_STATIC_URL_SAFE)
        document = document.replace(static("typography.css"), font_url)
        filename = f"{hashlib.sha256(path.encode()).hexdigest()[:16]}-{kind}.html"
        with open_viewer(filename) as viewer:
            viewer.write(document.encode())
        name = f"_archivebox/{filename}"
        # A previewer can use srcdoc to measure a sandboxed local file. Django
        # calls read_text only for documents the plugin actually embeds.
        if kind == "file":
            context.setdefault("STATIC_FILE_PREVIEWS", {})[path] = (generated / filename).read_text
        if kind == "full" and path in previews:
            # A full card can embed the portable previewer for
            # its primary output. Keep that URL available to its cards, too.
            context.setdefault("STATIC_FILE_PREVIEW_PATHS", {})[path] = previews[path]
        if kind == "card":
            return name
        if kind == "source":
            directory_previews[path] = name
        else:
            previews[path] = name

    directory_previews = {}
    directory_viewers = {}
    file_roles = get_snapshot_role_names("files")
    preview_directories = set()
    full_paths = set()
    files = {}
    file_mimes = {}
    rendered_files = set()
    for output in context["archiveresults"]:
        result = output.get("result")
        if result:
            manifest = result.output_file_map()
            for path in manifest:
                if relative := result.output_file_path(path, output_file_map=manifest):
                    files[relative] = directory / relative
                    file_mimes[relative] = str(manifest[path].get("mimetype") or "")
        if path := output.get("path"):
            files[str(path)] = directory / str(path)
    player_files = player_files or {}
    loose_players = {path: directory / path for path in sorted(player_files) if path not in files}
    files.update(loose_players)
    loose_items = {item["path"]: item for item in context["loose_items"]}
    # File origins cannot fetch sibling bytes. Package inputs once for the
    # installed viewers that read them; media and downloads keep their URLs.
    from collections import defaultdict

    from abx_plugins.plugins.base.filesystem import resolve_contained_file

    inputs = defaultdict(list)
    data_extensions = (".json", ".jsonld", ".jsonl", ".ndjson", ".txt", ".md", ".markdown", ".csv", ".tsv", ".xml", ".xmltei")
    data_extensions += (".log", ".http", ".ics", ".vtt", ".srt", ".description", ".mhtml")
    for name in files:
        if name.lower().endswith(data_extensions):
            inputs[name.partition("/")[0]].append(name)

    @lru_cache(maxsize=None)
    def package_file(name):
        filename = hashlib.sha256(name.encode()).hexdigest()[:16] + "-data.js"
        try:
            with resolve_contained_file(directory, name) as (source, _), source.open("rb") as reader, open_viewer(filename) as stream:
                # Multiples of three avoid padding between chunks. Only base64
                # reaches the script, never executable text from a capture.
                stream.write(b'document.currentScript.dataset.bytes="')
                while block := reader.read(3 * 65536):
                    stream.write(base64.b64encode(block))
                stream.write(b'";')
        except (FileNotFoundError, ValueError):
            return None
        return filename

    def portable_document(document, plugin, path):
        if not re.search(r"\bfetch\s*\(", document):
            return document
        # Viewers may narrow their inputs or require data from other captures.
        # Leave that knowledge with their installed presentation modules.
        select = getattr(plugin_module(plugin, "cards"), "static_preview_files", None)
        paths = inputs[path.partition("/")[0]]
        if path.lower().endswith((".html", ".htm")):
            paths = [*paths, path]
        if select:
            paths = select(paths=paths, files=files.keys())
        scripts = {name: filename for name in paths if (filename := package_file(name))}
        loader = render_to_string("static/preview_files.html", {"files": scripts})
        return document.replace("</head>", loader + "</head>", 1)

    # A full card can link to its own folder. Defer the folder until all
    # cards are saved so it can link back to the generated viewer.
    def queue_directory(relative):
        preview_directories.add(directory / relative)
        return (Path(relative) / "index.html").as_posix()

    if not in_place:
        context["STATIC_DIRECTORY_INDEX"] = queue_directory

    # File players and folder indexes write into the exported copy only.
    for path, source in () if in_place else files.items():
        if path in previews or not source.resolve().is_relative_to(directory.resolve()) or not source.is_file():
            continue
        output_url = "../" + quote(path, safe=_STATIC_URL_SAFE)
        mime = mimetypes.guess_type(source.name)[0] or ""
        document = ""
        kind = "file"
        provider = None
        previewer = get_file_previewer(path, file_mimes.get(path) or mime, root=directory)
        if previewer and previewer[1]:
            document = render_plugin_full_document(
                snapshot,
                path,
                None,
                previewer=previewer,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            document = portable_document(document, previewer[0], path)
            document = document.replace("</head>", CARD_TITLEBAR_SCRIPT + "</head>", 1)
        elif previewer:
            provider = previewer[0]
            from archivebox.config.common import get_config
            from archivebox.plugins.discovery import get_static_asset_bundle, read_static_assets

            asset_root = Path(context["STATIC_EXPORT_ROOT"]) / "_archivebox" / "viewers" / provider
            if not asset_root.exists() and "file-preview" in get_plugin_catalog()[provider].manifest.get("static_assets", {}):
                _, paths = get_static_asset_bundle("file-preview", provider=provider)
                for asset_path, data in read_static_assets(context.get("CONFIG") or get_config(), provider, paths).items():
                    target = asset_root / asset_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            static_base = quote(os.path.relpath(asset_root / "_static", generated), safe=_STATIC_URL_SAFE) + "/"
            document = render_plugin_file_preview(provider, source.name, output_url, static_base=static_base)
        elif asset_provider := player_files.get(path):
            # As on the live file route, let the viewer inspect the recording.
            # After redirects the submitted URL may never have been captured.
            response = render_plugin_full_response(
                source.name,
                output_url,
                provider=asset_provider,
                source_path=source,
                fallback_url=snapshot.url,
                static_base=f"viewers/{quote(asset_provider, safe='')}/_static/",
            )
            if response is not None:
                document = response[0]
                kind = "full"
                full_paths.add(path)
        elif source.suffix.lower() == ".zip":
            document = render_to_string(
                "static/directory_index.html",
                {"title": source.name, "output_path": output_url, "archive_size": source.stat().st_size},
            )
        elif source.suffix.lower() in {".md", ".markdown"}:
            if source.stat().st_size <= 10 * 1024 * 1024:
                document = _render_markdown_document(source.read_text(errors="replace"))
                base = "../" + quote(str(Path(path).parent), safe=_STATIC_URL_SAFE) + "/"
                document = document.replace("<head>", f'<head><base href="{escape(base)}">', 1)
        elif source.suffix.lower() in _TEXT_PREVIEW_EXTS or (mime.startswith("text/") and mime not in {"text/html", "text/css"}):
            if source.stat().st_size <= 10 * 1024 * 1024:
                document = _render_text_preview_document(source.read_text(errors="replace"), source.name)
        elif source.suffix.lower() in _IMAGE_PREVIEW_EXTS:
            document = _render_image_preview_document(output_url, source.name)
        if document:
            save(path, document, kind)
            if path in loose_players or path in loose_items:
                item = loose_items.setdefault(path, {"path": path, "name": path, "size": source.stat().st_size})
                item["preview_path"] = previews[path]
            if previewer:
                rendered_files.add(path)
            if previewer or path in player_files:
                parent = source.parent
                while parent != directory:
                    preview_directories.add(parent)
                    parent = parent.parent

    context["loose_items"] = list(loose_items.values())

    # Materialize the same native browser, preserving any original index page.
    def render_directory(relative):
        folder = directory / relative
        if folder == directory or not folder.resolve().is_relative_to(directory.resolve()) or not folder.is_dir():
            return
        index = folder / "index.html"
        if not index.exists():
            # file:// cannot fetch sibling source bytes. Give folder links a
            # portable viewer while keeping the rendered README/card targets.
            # The same file browser hosts saved documents on both surfaces.
            # Offline it needs local source bytes to switch views without HTTP.
            extensions = {".md", ".markdown", ".html", ".htm"}
            if str(relative) in file_roles:
                extensions.add(".txt")
            for source in folder.iterdir():
                if source.suffix.lower() not in extensions or not source.is_file() or source.stat().st_size > 10 * 1024 * 1024:
                    continue
                path = source.relative_to(directory).as_posix()
                if path in rendered_files and str(relative) not in file_roles:
                    continue
                card = path in full_paths and has_file_card(str(relative), source.name)
                if card or path in rendered_files:
                    # Source and the plugin reader use the same toolbar. Route
                    # the reader to its existing card so it keeps its heading,
                    # typography and discussion without fetching live options.
                    directory_viewers[path] = (previews[path], str(relative) if card else "")
                output_url = "../" + quote(path, safe=_STATIC_URL_SAFE)
                save(
                    path,
                    _render_text_preview_document(source.read_text(errors="replace"), source.name, download_url=output_url),
                    "source",
                )
            # A browser opened on disk cannot fetch siblings to assemble a
            # ZIP. Package the originals before generating child index pages.
            # Only portable copies materialize directory browsers.
            # Chrome ignores the download filename across opaque file: origins.
            # Keep the generated key in the parent and the folder name on disk.
            key = hashlib.sha256(folder.relative_to(directory).as_posix().encode()).hexdigest()[:16]
            stem = safe_zip_stem(folder.name, "archivebox")[:240]
            bundle = generated / key / f"{stem}.zip"
            bundle.parent.mkdir()
            root = folder.resolve()
            with zipfile.ZipFile(bundle, "x", zipfile.ZIP_DEFLATED) as archive:
                for entry in iter_visible_files(root, resolve=_resolve_contained_path):
                    archive.write(entry, Path(stem) / entry.relative_to(root))
            response = _render_directory_index(
                None,
                folder.relative_to(directory).as_posix(),
                folder,
                directory,
                static_previews=previews | directory_previews,
                static_viewers=directory_viewers,
                zip_url=quote(os.path.relpath(bundle, folder), safe="/"),
                static_export_root=context.get("STATIC_EXPORT_ROOT", CONSTANTS.DATA_DIR),
            )
            index.write_bytes(response.content)
            # file:// has no index resolution. Follow the folders the browser
            # actually lists, without walking unrelated captures or symlinks.
            if not in_place:
                for child in folder.iterdir():
                    if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                        continue
                    render_directory(child.relative_to(directory))
        return index.relative_to(directory).as_posix()

    for output in context["archiveresults"]:
        path = str(output.get("path") or "")
        result = output.get("result")
        name = get_plugin_name(output["name"])
        if result and name != get_plugin_name(result.plugin):
            # Two plugins can share the input file, never the generated page.
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                plugin=name,
                output_url="../" + quote(path, safe=_STATIC_URL_SAFE),
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            if document:
                previews[name, path] = save(f"{name}/{path}", portable_document(document, name, path), "card")
                output["static_full_preview"] = True
            continue
        if path in full_paths:
            output["static_full_preview"] = True
            continue
        if path in rendered_files:
            continue
        source = directory / path
        if not path or not source.resolve().is_relative_to(directory.resolve()) or not source.exists():
            continue
        result = output.get("result")
        output_url = "../" + quote(pages.get(path, path), safe=_STATIC_URL_SAFE)
        plugin = get_plugin_name(result.plugin) if result else Path(path).parts[0]
        document = ""
        if in_place and (previewer := get_file_previewer(path, file_mimes.get(path, ""), root=directory)) and previewer[1]:
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                previewer=previewer,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
            if document:
                save(path, portable_document(document, previewer[0], path), "file")
            continue
        if plugin_has_custom_full_response(plugin) and source.is_file():
            if in_place:
                continue
            response = render_plugin_full_response(
                source.name,
                output_url,
                source_path=source,
                fallback_url=snapshot.url,
                static_base="../_static/",
            )
            if response is not None:
                document = response[0]
        else:
            document = render_plugin_full_document(
                snapshot,
                path,
                result,
                output_url=output_url,
                snapshot_details_url="../index.html",
                context={**context, "STATIC_EXPORT_DIR": generated},
            )
        if document:
            if not plugin_has_custom_full_response(plugin):
                document = portable_document(document, plugin, path)
                document = document.replace("</head>", CARD_TITLEBAR_SCRIPT + "</head>", 1)
            save(path, document, "full")
            full_paths.add(path)
            output["static_full_preview"] = True

    for folder in sorted(preview_directories):
        render_directory(folder.relative_to(directory))
    if not in_place:
        context["STATIC_DIRECTORY_INDEX"] = render_directory
        context["STATIC_DIRECTORY_PREVIEWS"] = directory_previews

    # Like /_card/, use a separate document per result. Relative URLs and
    # location.href then work in card scripts, and large grids stay lazy.
    cards = context["STATIC_CARD_PATHS"] = {}
    for output in context["archiveresults"]:
        result = output.get("result")
        plugin = get_plugin_name(output["name"])
        if not result or not get_plugin_template(plugin, "card", fallback=False):
            continue
        key = result.pk if plugin == get_plugin_name(result.plugin) else (result.pk, plugin)
        if key in cards:
            continue
        # Discovery can choose a different existing output from the result's
        # original embed path, especially for partial or older collections.
        card_context = {**context, "STATIC_EXPORT_DIR": generated, "output_path_raw": pages.get(output["path"], output["path"])}
        fragment = render_plugin_card_document(template.Context(card_context), result, plugin=plugin)
        document = card_document(fragment, card_context, plugin=plugin)
        cards[key] = save(str(key), portable_document(document, plugin, output["path"]), "card")


def to_html(
    queryset,
    with_headers: bool = True,
    *,
    out_dir: Path | None = None,
    preview_paths: dict | None = None,
    player_files: dict | None = None,
    snapshot_order=None,
    public_only=False,
) -> str:
    """Generate main index HTML from snapshots"""
    from datetime import datetime

    from archivebox.config import VERSION
    from archivebox.config.version import get_COMMIT_HASH
    from django.template.loader import render_to_string

    config = get_config()

    export_root = Path(out_dir) if out_dir is not None else CONSTANTS.DATA_DIR
    write_static_ui_assets(export_root)
    template = "exports/static_index.html" if with_headers else "exports/minimal_index.html"
    snapshot_list = list(queryset) if snapshot_order is not None else list(queryset.iterator(chunk_size=500))
    if public_only:
        # Both the HTML and portable manifest read these temporary instances.
        # A public child can still have a private parent.
        folders = {folder.pk for folder in Folder.tree(public=True)}
        for snapshot in snapshot_list:
            if snapshot.folder_id not in folders:
                snapshot.folder_id = None
    if snapshot_order is not None:
        snapshot_list.sort(key=lambda snapshot: snapshot_order[str(snapshot.pk)])
    # Related links can target snapshots in a different database batch.
    exported_ids = snapshot_order if snapshot_order is not None else {str(item.pk) for item in snapshot_list}
    list_icon_plugins = set(get_snapshot_role_names("list_icon"))
    manifest_records = []
    card_paths = {}
    for snapshot in snapshot_list:
        # Unarchived snapshots still need an export destination before discovery.
        output_dir = export_root / snapshot.static_archive_path
        output_dir.mkdir(parents=True, exist_ok=True)
        # The list icon is part of the portable export too; an incomplete
        # hash manifest must not hide a file that is still on disk.
        outputs = snapshot.discover_outputs(include_filesystem_fallback=True, filesystem_index={})
        snapshot._public_list_icon_paths = [str(output.get("path") or "") for output in outputs if output.get("name") in list_icon_plugins]
        paths = snapshot.write_html_details(
            out_dir=output_dir,
            export_root=export_root if out_dir is not None else None,
            exported_ids=exported_ids,
            preview_paths=(preview_paths or {}).get(str(snapshot.pk), {}),
            player_files=(player_files or {}).get(snapshot.pk),
        )
        card_paths.update(paths)
        if with_headers or out_dir is not None:
            # Reuse one line for both manifests. Server paths are private and
            # stop working as soon as the ZIP is unpacked elsewhere.
            record = snapshot.to_dict(extended=True, static_export=True)
            record["output_dir"] = record["link_dir"] = record["archive_path"]
            line = to_json(record, indent=None, sort_keys=True) + "\n"
            if out_dir is not None:
                (output_dir / CONSTANTS.JSONL_INDEX_FILENAME).write_text(line)
            if with_headers:
                manifest_records.append(line)

    if with_headers:
        manifest = "".join(manifest_records)
        index = export_root / CONSTANTS.JSONL_INDEX_FILENAME
        if snapshot_order is None:
            atomic_write(str(index), manifest)
        else:
            # The worker owns a new staging directory until the part is complete.
            with index.open("a") as stream:
                stream.write(manifest)

    return render_to_string(
        template,
        {
            "version": VERSION,
            "git_sha": get_COMMIT_HASH() or VERSION,
            "num_links": str(len(exported_ids)),
            "continued": snapshot_order is not None and snapshot_order[str(snapshot_list[0].pk)] > 0,
            "remaining": snapshot_order is not None and snapshot_order[str(snapshot_list[-1].pk)] < len(snapshot_order) - 1,
            "date_updated": datetime.now(UTC).strftime("%Y-%m-%d"),
            "time_updated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
            "links": snapshot_list,
            "FOOTER_INFO": config.FOOTER_INFO,
            "STATIC_EXPORT": True,
            "STATIC_EXPORT_DIR": export_root,
            "STATIC_EXPORT_ROOT": export_root,
            "STATIC_CARD_PATHS": card_paths,
        },
    )


def write_html_details(
    snapshot,
    out_dir: Path | str | None = None,
    *,
    export_root: Path | None = None,
    exported_ids: set[str] | None = None,
    preview_paths: dict | None = None,
    player_files: dict[str, str] | None = None,
) -> dict:
    """Write the detail page and return its rendered cards for the collection index."""
    from django.template.loader import render_to_string

    output_dir = Path(out_dir) if out_dir is not None else snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    write_static_ui_assets(export_root or CONSTANTS.DATA_DIR)
    context = snapshot.get_html_details_context(static_export_dir=output_dir)
    if export_root is not None:
        context["STATIC_EXPORT_ROOT"] = export_root
        if exported_ids is not None:
            context["url_snapshots"] = [item for item in context["url_snapshots"] if str(item.pk) in exported_ids]
            context["related_years"] = [
                {**year, "snapshots": [item for item in year["snapshots"] if str(item.pk) in exported_ids]}
                for year in context["related_years"]
                if any(str(item.pk) in exported_ids for item in year["snapshots"])
            ]
            for year in context["related_years"]:
                year["latest"] = year["snapshots"][0]
    # list --html also needs working cards, but writes beside the originals.
    # Only a separate export may replace the snapshot's own JSONL manifest.
    if export_root is not None or output_dir == snapshot.output_dir:
        context["STATIC_PREVIEW_PATHS"] = dict(preview_paths or {})
        write_static_plugin_previews(context, player_files=player_files)
    rendered_html = render_to_string("core/snapshot.html", context)
    atomic_write(str(output_dir / CONSTANTS.HTML_INDEX_FILENAME), rendered_html)
    return context.get("STATIC_CARD_PATHS", {})
