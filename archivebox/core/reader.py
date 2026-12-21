"""Read captured text and review snapshot notes without changing saved files."""

from html import escape, unescape
from random import Random
from uuid import UUID

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Q
from django.http import Http404, HttpResponseBadRequest, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone

from archivebox.core.list_results_util import load_snapshot_list_results
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.core.tag_util import get_or_create_tag
from archivebox.misc.util import sanitize_html_text
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.plugins.output_groups import display_plugin_name, output_plugin_order
from archivebox.search.query import url_search_q

READING_TAGS = {"⭐️": "Favorite", "read-later": "Read later"}
REVIEW_VIEWS = {"daily": "Daily Review", "notes": "Notes", **READING_TAGS, "duplicates": "Duplicates", "all": "All snapshots"}
PAGE_SIZE = 12


def article_text(snapshot, selected):
    # Only open declared text on the admin host. Captured HTML and scripts
    # must stay on the isolated replay origin, even in reading mode.
    types = {"text/plain", "text/markdown", "text/vtt", "application/x-subrip"}
    plugins = [
        plugin.name
        for plugin in get_plugin_catalog().values()
        if plugin.manifest.get("snapshot_output_group") in {"article_text", "images", "embedded_media"}
        and types.intersection(plugin.manifest.get("output_mimetypes") or ())
    ]
    results = (
        snapshot.archiveresult_set.filter(plugin__in=plugins, status=ArchiveResult.StatusChoices.SUCCEEDED)
        .only("plugin", "output_files")
        .order_by("-created_at")
    )
    sources = {}
    for result in sorted(results, key=lambda row: output_plugin_order(row.plugin).sort_key(0)):
        manifest = result.output_file_map()
        for name, info in manifest.items():
            mime = (info.get("mimetype") or "text/plain").split(";")[0]
            if not name.lower().endswith((".txt", ".md", ".vtt", ".srt")) or mime not in types:
                continue
            if relative := result.output_file_path(name, manifest):
                sources[relative] = f"{display_plugin_name(result.plugin)} · {name}"
    if selected and selected not in sources:
        raise Http404

    # A single document can have many OCR outputs or subtitle languages.
    # Open the selected file only, or find the first available article.
    for relative in [selected] if selected else sources:
        try:
            with resolve_contained_file(snapshot.output_dir, relative) as (path, stat):
                if stat.st_size > 4 * 1024 * 1024:
                    continue
                text = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        if text:
            if relative.lower().endswith(".txt"):
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                if len(lines) > 1 and lines[0] == snapshot.title:
                    lines.pop(0)
                text = "\n\n".join(lines)
            return text, relative, sources
    return "", selected, sources


def reader_view(admin, request, object_id):
    try:
        snapshot = get_object_or_404(Snapshot, pk=object_id)
    except ValidationError as error:
        raise Http404 from error
    if not admin.has_view_or_change_permission(request, snapshot):
        raise PermissionDenied
    editable = admin.has_change_permission(request, snapshot)
    if request.method == "POST":
        if not editable:
            raise PermissionDenied
        if "tag" in request.POST:
            name = request.POST["tag"]
            if name not in READING_TAGS or request.POST.get("enabled") not in {"0", "1"}:
                return HttpResponseBadRequest("Invalid tag.")
            enabled = request.POST["enabled"] == "1"
            if enabled:
                tag, _ = get_or_create_tag(name, created_by=request.user)
                snapshot.add_tag_ids([tag.pk])
            else:
                snapshot.remove_tag_ids(snapshot.tags.filter(name__iexact=name).values_list("pk", flat=True))
            return JsonResponse({"enabled": enabled})

        if "notes" not in request.POST or "original" not in request.POST or "\x00" in request.POST["notes"]:
            return HttpResponseBadRequest("Invalid notes.")
        # A second tab or another editor may have saved since this reader
        # opened. Compare only notes so a running capture never blocks edits.
        notes = sanitize_html_text(escape(request.POST["notes"].replace("\r\n", "\n"), quote=False))
        if unescape(snapshot.notes).replace("\r\n", "\n") != request.POST["original"] or not Snapshot.objects.filter(
            pk=snapshot.pk,
            notes=snapshot.notes,
        ).update(
            notes=notes,
            modified_at=timezone.now(),
        ):
            return JsonResponse({"error": "Notes changed. Copy your edits before reloading."}, status=409)
        return JsonResponse({"notes": unescape(notes)})
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET", "POST"])

    article, source, sources = article_text(snapshot, request.GET.get("source"))
    tags = {name.casefold() for name in snapshot.tags.values_list("name", flat=True)}
    return render(
        request,
        "admin/core/snapshot/reader.html",
        {
            **admin.admin_site.each_context(request),
            "title": "Reader",
            "snapshot": snapshot,
            "article": article,
            "source": source,
            "sources": sources,
            "editable": editable,
            "notes": unescape(snapshot.notes),
            "reading_tags": [(name, label, name in tags) for name, label in READING_TAGS.items()],
        },
    )


def review_view(admin, request):
    if not admin.has_view_or_change_permission(request):
        raise PermissionDenied
    view = request.GET.get("view", "daily")
    if view not in REVIEW_VIEWS:
        return HttpResponseBadRequest("Invalid review.")
    query = request.GET.get("q", "").strip()
    rows = Snapshot.objects.order_by("-pk")
    if query:
        rows = rows.filter(
            Q(title__icontains=query)
            | url_search_q(query)
            | Q(notes__icontains=escape(query, quote=False))
            | Q(tags__name__icontains=query),
        ).distinct()
    if view in ("daily", "notes"):
        rows = rows.exclude(notes="")
    elif view == "duplicates":
        # A later capture can preserve a changed page. Keep the first capture
        # out of the list and let the reader compare versions before cleanup.
        earlier = Snapshot.objects.filter(url=OuterRef("url")).filter(
            Q(created_at__lt=OuterRef("created_at")) | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk")),
        )
        rows = rows.filter(Exists(earlier))
    elif view == "⭐️":
        # The default Favorites smart folder includes custom tags containing a star.
        rows = rows.filter(tags__name__contains="⭐").distinct()
    elif view in READING_TAGS:
        rows = rows.filter(tags__name__iexact=view)
    rows = rows.only("id", "title", "url", "notes", "bookmarked_at", "modified_at", "status")
    # Seek into the ordered primary keys rather than sorting the collection
    # by RANDOM(). Wrap at the end so small collections still show every item.
    daily = view == "daily"
    shuffled = "shuffle" in request.GET
    more = False
    if daily or shuffled:
        ids = rows.values_list("pk", flat=True)
        newest = ids.first()
        cards = []
        if newest:
            oldest = ids.last()
            rng = Random(None if shuffled else f"{timezone.localdate()}:{request.user.pk}")
            pivot = UUID(int=rng.randint(oldest.int, newest.int))
            cards = list(rows.filter(pk__lte=pivot)[:PAGE_SIZE])
            if len(cards) < PAGE_SIZE:
                cards.extend(rows.filter(pk__gt=pivot)[: PAGE_SIZE - len(cards)])
            rng.shuffle(cards)
    else:
        if before := request.GET.get("before"):
            try:
                rows = rows.filter(pk__lt=UUID(before))
            except ValueError:
                return HttpResponseBadRequest("Invalid snapshot.")
        cards = list(rows[: PAGE_SIZE + 1])
        more = len(cards) > PAGE_SIZE
        cards = cards[:PAGE_SIZE]
    results = load_snapshot_list_results(cards, images_only=True, grid=True)
    for card in cards:
        card._snapshot_thumbnail_image_paths = results[card.pk].thumbnail_image_paths
        card.notes = unescape(card.notes)
    return render(
        request,
        "admin/core/snapshot/review.html",
        {
            **admin.admin_site.each_context(request),
            "title": "Review",
            "cards": cards,
            "views": REVIEW_VIEWS,
            "view": view,
            "query": query,
            "before": cards[-1].pk if more else None,
        },
    )
