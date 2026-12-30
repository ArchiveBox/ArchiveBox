"""Render a bounded preview for a single Share email."""

from copy import copy
from email import policy as email_policy
from email.message import MIMEPart
from io import BytesIO
from stat import S_ISREG
from typing import cast
from urllib.parse import urlsplit

from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError
from django.db.models import Q
from django.http import Http404
from django.template.loader import render_to_string
from django.utils.text import Truncator

from archivebox.core.list_results_util import load_snapshot_list_results, snapshot_favicon_paths
from archivebox.core.models import Snapshot, SnapshotQuerySet
from archivebox.core.permissions import discoverable_snapshots_queryset, folder_descendants
from archivebox.core.routes_util import build_snapshot_detail_url
from django_abx_search.pagination.db import preview_query_budget, preview_timed_out
from django_abx_search.pagination.paginators import queryset_page_count
from archivebox.misc.serve_static import _open_archive_path


def folder_preview(request, folder):
    if not (request.user.has_perm("core.view_snapshot") or request.user.has_perm("core.change_snapshot")):
        return [], ""
    snapshots = Snapshot.objects.all()
    try:
        with preview_query_budget(snapshots.db, 150):
            snapshots = cast(SnapshotQuerySet, discoverable_snapshots_queryset(request, snapshots))
            # A private invitation grants the physical folder tree. A public
            # link or saved search cannot share the sender's private matches.
            visible = Q(permissions="public")
            if folder.permissions == "private" and (not folder.is_smart or folder.is_container):
                ids = folder_descendants({folder.pk}) if folder.is_container else [folder.pk]
                visible |= Q(folder_id__in=ids)
            if folder.is_smart:
                snapshots = snapshots.filter(visible).in_folder(folder.pk)
            else:
                snapshots = snapshots.filter(folder=folder).order_by("-bookmarked_at", "-created_at", "id")
            # Storage paths need the creator, never the crawl's full list of seed URLs.
            snapshots = (
                snapshots.filter(visible)
                .select_related("crawl__created_by")
                .only("url", "status", "title", "timestamp", "created_at", "bookmarked_at", "fs_version", "crawl__created_by__username")
            )
            # Only a fourth row can justify a separate total.
            rows = list(snapshots[:4])
        count = len(rows) if len(rows) <= 3 else queryset_page_count(snapshots, milliseconds=75)
    except DatabaseError as error:
        if not preview_timed_out(error):
            raise
        return [], ""
    except ValidationError:
        # A referenced folder may have been deleted since the rule was saved.
        return [], ""
    return rows, ("4+ snapshots" if count is None else f"{count} snapshot{'s' if count != 1 else ''}")


class ShareEmail(EmailMultiAlternatives):
    images: list[MIMEPart]

    def message(self, *, policy=email_policy.default):
        message = super().message(policy=policy)
        if self.images and (html := message.get_body(("html",))) is not None:
            # Keep images with the HTML alternative. Loose attachments can
            # appear a second time below the message in Apple Mail.
            html.make_related()
            for image in self.images:
                html.attach(image)
        return message


def inline_image(request, snapshot, path, *, icon, width):
    from PIL import Image, ImageOps

    # Only embed locally available, re-encoded pixels. Never load a live site,
    # restore an evicted capture, or send a raw archived file to a mail client.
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
                    resized = ImageOps.fit(image, (width, width * 5 // 8), method=Image.Resampling.BILINEAR, centering=(0.5, 0)).convert(
                        "RGB",
                    )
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
    items, images = [], []
    for snapshot in snapshots:
        summary = results[snapshot.pk]
        # Omit the original path even from the plain text and link targets.
        # Some captures also use the source URL as their page title.
        try:
            host = (urlsplit(snapshot.url).hostname or "").removeprefix("www.")
        except ValueError:
            host = ""
        title = snapshot.title_stripped
        if not title or title == snapshot.url or "://" in title or (host and f"{host}/" in title.lower()):
            title = host or "Snapshot"
        href = url
        if not single:
            href = f"{url}?snapshot={snapshot.pk}" if private else build_snapshot_detail_url(snapshot, request=request)
        item = {
            "title": Truncator(title).chars(120),
            "domain": host if host != title else "",
            "href": href,
            "initial": (host or title)[:1].upper(),
        }
        # A full-page capture may exceed the decode limit even when a
        # smaller viewport is saved. Bound the number of local file reads.
        paths = [path for _, path in summary.thumbnail_image_paths[:2]]
        for key, candidates in (("thumbnail", paths), ("icon", list(snapshot_favicon_paths(summary.results))[:2])):
            # Never attach an unused icon when the domain doubles as the title.
            if key == "icon" and not item["domain"] and (single or "thumbnail" in item):
                continue
            for path in candidates:
                if image := inline_image(request, snapshot, path, icon=key == "icon", width=672 if single else 192):
                    item[key], part = image
                    images.append(part)
                    break
        items.append(item)
    title = items[0]["title"] if single else record.name
    if private:
        access = f"To open this private {kind}, sign in or create a guest account with"
    elif record.permissions == "unlisted":
        access = "Anyone with this link can view the saved page."
    else:
        access = "This saved page is public." if single else "Open this public folder to browse the saved pages."
    footer = "If you weren’t expecting this email, you can ignore it."
    lines = [f"{subject} on ArchiveBox.", ""]
    if not single:
        lines.extend([title, count, ""])
    for item in items:
        lines.append(item["title"])
        if item["domain"]:
            lines.append(item["domain"])
        if not single:
            lines.append(item["href"])
        lines.append("")
    if has_more:
        lines.extend(["…", ""])
    lines.extend([f"{access} {email}." if private else access, "", footer, "", action, url])
    context = {
        "subject": subject,
        "title": title,
        "items": items,
        "count": count,
        "has_more": has_more,
        "access": access,
        "action": action,
        "url": url,
        "footer": footer,
        "snapshot": record if single else None,
        "recipient": email if private else None,
    }
    html = render_to_string("registration/share_email.html", context)
    message = ShareEmail(
        f"{subject} on ArchiveBox",
        "\n".join(lines),
        request.archivebox_config.DEFAULT_FROM_EMAIL,
        [email],
    )
    message.images = images
    message.attach_alternative(html, "text/html")
    return message
