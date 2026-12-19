"""Temporary thumbnails for the snapshot lists during capture."""

import asyncio
import base64
from heapq import nlargest
from io import BytesIO
from pathlib import Path

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from django.core.cache import caches
from PIL import Image

from archivebox.plugins.discovery import get_plugin_presentation_module, get_snapshot_role_names


def primary_html(event) -> str:
    # A mirror may contain many HTML frames. Only the producer's primary
    # result represents the requested URL. Never discover from a directory scan.
    for file in event.output_files:
        if file.size and file.mimetype in {"text/html", "application/xhtml+xml"}:
            path = file.path if getattr(file, "root_relative", False) else f"{event.plugin}/{file.path}"
            if path == event.output_str:
                return path
    return ""


def largest_image(root, event):
    # Read just headers for a bounded number of candidates, ignoring pixels
    # and sprite strips. List icons already have their own renderer.
    images = (f for f in event.output_files if f.size and f.mimetype.startswith("image/"))
    best = (0, "")
    for file in nlargest(12, images, key=lambda f: f.size):
        path = file.path if getattr(file, "root_relative", False) else f"{event.plugin}/{file.path}"
        try:
            with resolve_contained_file(root, path) as (source, _), Image.open(source) as img:
                w, h = img.size
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
        if min(w, h) >= 12 and max(w, h) <= 6 * min(w, h):
            best = max(best, (w * h, path))
    return best


def thumbnail(provider, url, root, path):
    context = {"url": url, "output_dir": root, "output_str": path, "output_files": {path: {}}}
    title, data = provider(context)
    if data:
        # Never render bytes from metadata directly on the list origin.
        try:
            with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF", "AVIF")) as image:
                if image.width * image.height <= 8_000_000:
                    image.thumbnail((720, 480), Image.Resampling.LANCZOS)
                    buf = BytesIO()
                    image.convert("RGB").save(buf, "JPEG", quality=88)
                    return title, "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    return title, ""


class SnapshotPreview:
    def __init__(self, service):
        self.key = f"live:{service.snapshot.id}"
        self.url = service.url
        self.root = Path(service.output_dir)
        self.total = len(service.hooks)
        self.title = self.image = ""
        self.area = 0
        self.tasks = set()
        self.providers = []

    async def start(self, service):
        for plugin, hook in service.hooks:
            provider = getattr(get_plugin_presentation_module(plugin.name), "snapshot_thumbnail", None)
            if provider and provider not in self.providers and await service._should_create_output_dir(plugin, hook):
                self.providers.append(provider)
        await self.publish()

    async def publish(self):
        await caches["thumbnails"].aset(self.key, (self.total, self.title, self.image), 3600)

    async def update(self, event):
        if event.status != "succeeded" or not event.output_files or self.area == float("inf"):
            return
        if event.plugin in get_snapshot_role_names("primary_preview"):
            self.area = float("inf")
            return
        if self.providers and (path := primary_html(event)):
            # Never wait for a remote image on the result bus. The task
            # writes only the temporary cache, never the snapshot directory.
            task = asyncio.create_task(self.cover(path))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        if event.plugin not in get_snapshot_role_names("list_icon") and any(f.mimetype.startswith("image/") for f in event.output_files):
            area, image = await asyncio.to_thread(largest_image, self.root, event)
            if area > self.area:
                self.area, self.image = area, image
                await self.publish()

    async def cover(self, path):
        for provider in self.providers:
            title, image = await asyncio.to_thread(thumbnail, provider, self.url, self.root, path)
            if self.area == float("inf"):
                return
            self.title = self.title or title
            if image:
                self.area, self.image = float("inf"), image
            await self.publish()
            if image:
                return

    def close(self):
        for task in self.tasks:
            task.cancel()
