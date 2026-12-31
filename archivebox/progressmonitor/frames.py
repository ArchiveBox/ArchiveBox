"""On-demand live frames for capture workers with node-local temporary storage."""

import asyncio
import base64
import hashlib
import logging
import os
import time
from collections import deque
from contextlib import closing
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import connection


def _cipher():
    # PostgreSQL notifications can be observed by other database clients.
    # Both ends already share the collection secret. Keep private captures
    # authenticated and encrypted even in transit between trusted nodes.
    key = hashlib.sha256(f"archivebox.screencast:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


async def serve_frames(crawl_id, previews, tmp_dir):
    """One subscription per active crawl, never one per tab or page viewer."""

    import psycopg
    from psycopg import sql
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

    params = connection.settings_dict
    cipher = _cipher()
    try:
        async with await psycopg.AsyncConnection.connect(
            dbname=params["NAME"],
            user=params["USER"],
            password=params["PASSWORD"] or None,
            host=params["HOST"],
            port=params["PORT"],
            autocommit=True,
            connect_timeout=3,
        ) as db:
            await db.execute(sql.SQL("LISTEN {}").format(sql.Identifier(f"abx_frames_{crawl_id.hex}")))
            pending = deque()
            while True:
                # psycopg yields a whole packet even with stop_after=1. Drain
                # it before replying on the same connection or simultaneous
                # requests for sibling tabs can lose every reply but the first.
                if not pending:
                    async for event in db.notifies(stop_after=1):
                        pending.append(event)
                event = pending.popleft()
                try:
                    request = cipher.decrypt(event.payload.encode(), ttl=3)
                    nonce, snapshot_id, source = request.decode().split(":")
                except (ValueError, InvalidToken):
                    continue
                # A running hook may not have a JPEG yet. Reply immediately
                # so the viewer can try another tab without a peer timeout.
                data = b""
                try:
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
                except (OSError, ValueError):
                    pass
                if len(data) > 512 * 1024:
                    data = b""
                # NOTIFY has an 8000-byte payload ceiling. A single statement
                # delivers ordered chunks together without writing table rows.
                token = cipher.encrypt(nonce.encode() + data).decode()
                await db.execute(
                    "SELECT pg_notify(%s, i::text || ':' || substr(%s, i, 7800)) FROM generate_series(1, %s, 7800) i",
                    (f"abx_reply_{nonce}", token, len(token) + 1),
                )
    except psycopg.Error:
        logging.getLogger(__name__).exception("Live frame subscription disconnected")


def request_frame(crawl_id, snapshot_id, source: float | str):
    """Request a frame since a timestamp or a saved preview by filename."""
    cipher = _cipher()
    nonce = uuid4().hex
    channel = f"abx_reply_{nonce}"
    request = cipher.encrypt(f"{nonce}:{snapshot_id.hex}:{source}".encode()).decode()
    with connection.cursor() as cursor:
        cursor.execute(f"LISTEN {channel}")
        try:
            cursor.execute("SELECT pg_notify(%s, %s)", [f"abx_frames_{crawl_id.hex}", request])
            deadline = time.monotonic() + 0.5
            token = bytearray()
            with closing(connection.connection.notifies(timeout=0.5)) as notifications:
                for event in notifications:
                    if time.monotonic() > deadline or len(token) > 700000:
                        break
                    if event.channel != channel:
                        continue
                    offset, _, chunk = event.payload.partition(":")
                    if offset != str(len(token) + 1):
                        break
                    token.extend(chunk.encode())
                    if len(chunk) < 7800:
                        try:
                            reply = cipher.decrypt(bytes(token), ttl=3)
                        except InvalidToken:
                            break
                        if reply.startswith(nonce.encode()):
                            return reply[len(nonce) :] or None
                        break
        finally:
            if not connection.connection.closed:
                cursor.execute(f"UNLISTEN {channel}")
    return None
