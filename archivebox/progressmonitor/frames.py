"""On-demand live frames for capture workers with node-local temporary storage."""

import asyncio
import base64
import hashlib
import os
from functools import partial

from django_live_progress import frames

# Web and runner processes can upgrade independently, so the wire names
# and the shared signing salt must remain stable across deployments.
_transport = {"prefix": "abx", "salt": "archivebox.screencast"}
request_frame = partial(frames.request_frame, **_transport)


async def serve_frames(crawl_id, previews, tmp_dir):
    """One subscription per active crawl, never one per tab or page viewer."""

    from archivebox.plugins.discovery import (
        get_plugin_default_output_path,
        get_plugin_name,
        get_screenshot_filenames,
        get_snapshot_role_names,
    )

    # The transport takes a filename only. Resolve it locally from the
    # registered providers and never open an arbitrary path from the request.
    icons = get_snapshot_role_names("list_icon")
    paths = {}
    # Active captures serve frames before the storage worker even sees a
    # sealed snapshot. Use the same declared paths as the admin request.
    for plugin in (*icons, *get_snapshot_role_names("primary_preview")):
        if plugin != get_plugin_name(plugin):
            continue
        default = get_plugin_default_output_path(plugin)
        filenames = get_screenshot_filenames(plugin) or ((default.removeprefix(f"{plugin}/"),) if default else ())
        for filename in filenames:
            paths.setdefault(filename, (plugin, f"{plugin}/{filename}"))

    async def read_frame(snapshot_id, source):
        data = b""
        preview = previews.get(snapshot_id)
        # Resolve only the runner's own active snapshot, never an
        # output path supplied by the requesting web process.
        if preview and source == "cover":
            # SnapshotPreview has already decoded and re-encoded
            # this image. Never accept a file name from the viewer.
            if preview.image.startswith("data:image/jpeg;base64,"):
                data = base64.b64decode(preview.image.partition(",")[2])
        elif preview and source in paths and paths[source][0] in icons:
            # Use the same contained-file checks as snapshot cards.
            # The admin has already checked the output manifest.
            from abx_plugins.plugins.base.filesystem import resolve_contained_file

            def read_icon():
                with resolve_contained_file(preview.root, paths[source][1]) as (path, _), path.open("rb") as icon:
                    return icon.read(512 * 1024 + 1)

            data = await asyncio.to_thread(read_icon)
        elif preview and source in paths:
            # The worker may be the only node with the saved image
            # until upload finishes. Resize off the capture loop.
            from archivebox.misc.serve_static import screenshot_thumbnail

            thumbnail = await asyncio.to_thread(screenshot_thumbnail, None, paths[source][1], preview.root)
            if thumbnail is not None:
                data = thumbnail.content
        elif preview:
            key = hashlib.sha256(os.path.abspath(preview.root).encode()).hexdigest()
            frame = tmp_dir / "chrome_screencast" / key / "latest.jpg"
            with frame.open("rb") as image:
                if os.fstat(image.fileno()).st_mtime >= float(source):
                    data = image.read(512 * 1024 + 1)
        return data

    await frames.serve_frames(crawl_id, read_frame, **_transport)
