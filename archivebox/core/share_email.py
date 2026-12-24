"""Render a bounded preview for a single Share email."""

from copy import copy
from email.message import MIMEPart
from io import BytesIO
from stat import S_ISREG
from urllib.parse import urlsplit

from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError
from django.db.models import Q
from django.http import Http404
from django.template.loader import render_to_string
from django.utils.text import Truncator

from archivebox.core.list_results_util import load_snapshot_list_results, snapshot_favicon_paths
from archivebox.core.models import Snapshot
from archivebox.core.permissions import discoverable_snapshots_queryset, folder_descendants
from archivebox.core.smart_folders import RuleQuery
from archivebox.misc.db import preview_query_budget, preview_timed_out
from archivebox.misc.paginators import snapshot_page_count
from archivebox.misc.serve_static import _open_archive_path


def folder_preview(request, folder):
    if not (request.user.has_perm("core.view_snapshot") or request.user.has_perm("core.change_snapshot")):
        return [], ""
    snapshots = Snapshot.objects.all()
    try:
        with preview_query_budget(snapshots.db, 150):
            snapshots = discoverable_snapshots_queryset(request, snapshots)
            # A private invitation grants the physical folder tree. A public
            # link or saved search cannot share the sender's private matches.
            visible = Q(permissions="public")
            if folder.permissions == "private" and (not folder.is_smart or folder.is_container):
                ids = folder_descendants({folder.pk}) if folder.is_container else [folder.pk]
                visible |= Q(folder_id__in=ids)
            if folder.is_smart:
                snapshots = snapshots.filter(RuleQuery().folder(folder.pk)).order_by(*RuleQuery.ordering(folder))
            else:
                snapshots = snapshots.filter(folder=folder).order_by("-bookmarked_at", "-created_at", "id")
            snapshots = snapshots.filter(visible)
            # Look ahead once. Only a fourth row can justify a separate total.
            rows = list(
                snapshots.select_related("crawl__created_by").only(
                    "id",
                    "status",
                    "title",
                    "url",
                    "fs_version",
                    "bookmarked_at",
                    "created_at",
                    "timestamp",
                    "crawl__created_by__username",
                )[:4],
            )
        count = len(rows) if len(rows) <= 3 else snapshot_page_count(snapshots, milliseconds=75)
    except DatabaseError as error:
        if not preview_timed_out(error):
            raise
        return [], ""
    except ValidationError:
        # A referenced folder may have been deleted since the rule was saved.
        return [], ""
    return rows, ("4+ snapshots" if count is None else f"{count} snapshot{'s' if count != 1 else ''}")


def inline_image(request, snapshot, path, *, icon=False):
    from PIL import Image

    # Only embed locally available, re-encoded pixels. Never load a live site,
    # restore an evicted capture, or send a raw archived file to a mail client.
    if not path:
        return None
    preview_request = copy(request)
    preview_request.archivebox_snapshot = snapshot
    try:
        with _open_archive_path(snapshot.output_dir, path, case_sensitive=True, request=preview_request) as (_, _, _, pinned, info):
            if pinned is None or not S_ISREG(info.st_mode) or info.st_size > 8 * 1024 * 1024:
                return None
            with pinned.open("rb") as source, Image.open(source, formats=("PNG", "JPEG", "WEBP", "ICO", "GIF")) as image:
                if image.width * image.height > 8_000_000:
                    return None
                if icon:
                    image.thumbnail((32, 32))
                    resized = image.convert("RGBA")
                else:
                    # Keep the top of a full-page screenshot in the same frame
                    # as a viewport capture, without stretching the page.
                    width = min(image.width, image.height * 8 // 5)
                    height = max(1, width * 5 // 8)
                    left = (image.width - width) // 2
                    resized = image.resize((320, 200), Image.Resampling.BILINEAR, box=(left, 0, left + width, height)).convert("RGB")
                output = BytesIO()
                resized.save(output, "PNG" if icon else "JPEG", quality=80)
    except (OSError, ValueError, SyntaxError, Http404, SuspiciousFileOperation, Image.DecompressionBombError):
        return None
    cid = f"{'icon' if icon else 'preview'}-{snapshot.pk}@archivebox"
    part = MIMEPart()
    part.set_content(output.getvalue(), maintype="image", subtype="png" if icon else "jpeg", disposition="inline", cid=f"<{cid}>")
    return cid, part


def share_message(request, record, email, url):
    single = isinstance(record, Snapshot)
    private = record.permissions == "private"
    kind = record._meta.model_name
    sender = request.user.get_username()
    subject = f"{sender} invited you to view a private {kind}" if private else f"{sender} shared a {kind} with you"
    action = "Accept invitation" if private else f"View {kind}"
    rows, count = ([record], "") if single else folder_preview(request, record)
    snapshots, has_more = rows[:3], len(rows) > 3
    # Reuse the grid's single batch of saved screenshot and favicon paths.
    results = load_snapshot_list_results(snapshots, images_only=True, grid=True)
    items, attachments = [], []
    for snapshot in snapshots:
        summary = results[snapshot.pk]
        image_path = summary.thumbnail_image_paths[0][1] if summary.thumbnail_image_paths else None
        icon_path = next(iter(snapshot_favicon_paths(summary.results)), None)
        # Avoid putting credentials, query tokens or fragments in an inbox.
        try:
            parsed = urlsplit(snapshot.url)
            original = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()
        except ValueError:
            original = ""
        title = snapshot.title_stripped
        if not title or title == snapshot.url:
            title = original or "Snapshot"
        item = {"title": Truncator(title).chars(120), "url": original}
        for key, path in (("thumbnail", image_path), ("icon", icon_path)):
            if image := inline_image(request, snapshot, path, icon=key == "icon"):
                item[key], part = image
                attachments.append(part)
        items.append(item)
    title = items[0]["title"] if single else record.name
    lines = [f"{subject} on ArchiveBox.", ""]
    if not single:
        lines.extend([title, count, ""])
    for item in items:
        lines.extend([item["title"], item["url"], ""])
    if has_more:
        lines.extend(["…", ""])
    if private:
        lines.extend([f"Sign in or create an account with {email}.", ""])
    lines.extend([action, url])
    html = render_to_string(
        "registration/share_email.html",
        {
            "subject": subject,
            "title": title,
            "snapshot": record if single else None,
            "items": items,
            "count": count,
            "has_more": has_more,
            "recipient": email if private else None,
            "action": action,
            "url": url,
        },
    )
    message = EmailMultiAlternatives(f"{subject} on ArchiveBox", "\n".join(lines), request.archivebox_config.DEFAULT_FROM_EMAIL, [email])
    message.attach_alternative(html, "text/html")
    for part in attachments:
        message.attach(part)
    return message
