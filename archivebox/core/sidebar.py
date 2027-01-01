"""Bounded, keyset-paginated navigation shared by the two snapshot libraries."""

from typing import cast
from collections import defaultdict
from urllib.parse import urlencode

from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, Q
from django.db.models.functions import Lower
from django.http import JsonResponse
from django_folder_sidebar.views import SidebarPage, sidebar_navigation, sidebar_response
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET
from django.views.decorators.cache import never_cache

from archivebox.config.common import get_request_config
from archivebox.core.domain_grouping import domain_row_data
from archivebox.exports.queryset import normalize_export_query
from archivebox.core.list_results_util import favicon_results, snapshot_favicon_data
from archivebox.core.models import Folder, Snapshot, Tag, SnapshotQuerySet
from archivebox.core.permissions import can_view_snapshots, discoverable_snapshots_queryset, public_snapshots_queryset, scoped_records
from archivebox.exports.urls import build_snapshot_export_urls
from archivebox.core.sidebar_ranked import ranked_domains_page, ranked_tags_page
from django_tag_editor.tag_colors import tag_color_style
from archivebox.core.snapshot_list_cache import read_snapshot_list, save_snapshot_list, snapshot_list_key
from archivebox.core.tag_util import _tag_snapshot_memberships


SIDEBAR_PAGE_SIZE = 100
DOMAIN_SIDEBAR_PAGE_SIZE = 50
INITIAL_FOLDER_PAGE_SIZE = 50
SIDEBAR_SORTS = {"count": "Most snapshots", "size": "Total size", "name": "Alphabetical", "newest": "Newest snapshot first"}
SORTABLE_SIDEBARS = {"tags", "domains", "importers", "personas", "scheduled-crawls", "crawls"}

SIDEBAR_SCOPES = {"folders": "folder", "tags": "tag", "domains": "domain"}

OBJECT_SIDEBAR_MODES = {
    "personas": ("Personas", "Find a persona", "library-user", ("persona",)),
    "importers": ("Importers", "Find an importer", "library-tray", ("importer",)),
    "scheduled-crawls": ("Scheduled Crawls", "Find a scheduled crawl", "library-schedule", ("crawl_schedule", "crawl")),
    "crawls": ("Crawls", "Find a crawl", "library-tree", ("crawl_date", "crawl")),
}


def _object_sidebar_adapters(request, public):
    if public:
        return {}
    from archivebox.core.sidebar_crawls import crawl_add_actions, crawl_entries_page, crawl_sidebar_allowed
    from archivebox.core.sidebar_importers import importer_add_actions, importer_entries_page, importer_sidebar_allowed
    from archivebox.core.sidebar_personas import persona_add_actions, persona_entries_page, persona_sidebar_allowed
    from archivebox.core.sidebar_schedules import schedule_add_actions, schedule_entries_page, schedule_sidebar_allowed

    return {
        mode: (page, actions)
        for mode, allowed, page, actions in (
            ("personas", persona_sidebar_allowed, persona_entries_page, persona_add_actions),
            ("importers", importer_sidebar_allowed, importer_entries_page, importer_add_actions),
            ("scheduled-crawls", schedule_sidebar_allowed, schedule_entries_page, schedule_add_actions),
            ("crawls", crawl_sidebar_allowed, crawl_entries_page, crawl_add_actions),
        )
        if allowed(request)
    }


def _sidebar_template(mode):
    if mode == "folders":
        return "core/folder_tree.html"
    if mode in OBJECT_SIDEBAR_MODES:
        return "core/sidebar_object_entries.html"
    return "core/sidebar_entries.html"


def _sidebar_sort(request):
    sort = request.GET.get("sidebar_sort")
    return sort if sort in SIDEBAR_SORTS else "count"


def _sidebar_view_filters(request):
    filters = normalize_export_query(request.GET)
    for key in ("cursor", "sidebar_q", "parent"):
        filters.pop(key, None)
    return filters


def sidebar_search_placeholder(request, *, entries=(), folder_tree=None, public=False):
    fallback = "Search snapshots..."
    scopes = [(scope, request.GET[scope]) for scope in SIDEBAR_SCOPES.values() if request.GET.get(scope)]
    if len(scopes) != 1:
        return fallback
    scope, value = scopes[0]

    try:
        if scope == "folder":
            if value == "unfiled":
                return fallback
            # Full pages already have the folder tree. Toolbar-only search
            # responses do not render that tree and need just the selected row.
            if folder_tree is None and public:
                folder_tree = Folder.tree(public=True, request=request)
            if folder_tree is None:
                name = scoped_records(request.user, Folder.objects.filter(pk=value)).values_list("name", flat=True).first()
            else:
                name = next((folder.name for folder in folder_tree if str(folder.pk) == value), None)
            icon = "📂"
        else:
            name = next((entry["name"] for entry in entries if entry["selected"] and entry["filter_value"] == value), None)
            if scope == "tag":
                icon = "🏷️"
                if name is None and value.isdecimal():
                    tags = Tag.objects.filter(pk=value)
                    if public:
                        scope_qs = discoverable_snapshots_queryset(request, Snapshot.objects.all())
                        membership = _tag_snapshot_memberships().filter(snapshot__in=scope_qs)
                        tags = tags.filter(Exists(membership))
                    else:
                        tags = scoped_records(request.user, tags)
                    name = tags.values_list("name", flat=True).first()
            else:
                icon = "🌐"
                if name is None and "," not in value:
                    Snapshot.objects.domain_q(value)
                    name = value.strip().removeprefix("*.")
    except (ValueError, ValidationError):
        return fallback
    return f"Search in {icon} {name}..." if name else fallback


def sidebar_context(request, *, public=False, folder_tree=None):
    adapters = _object_sidebar_adapters(request, public)
    modes = {
        "folders": ("Folders", "Find a folder", "library-pages", ("folder",)),
        "tags": ("Tags", "Find a tag", "library-tag", ("tag",)),
        "domains": ("Domains", "Find a domain", "library-globe", ("domain",)),
        **{key: OBJECT_SIDEBAR_MODES[key] for key in adapters},
    }
    mode = request.GET.get("sidebar", "folders")
    if mode not in modes:
        mode = "folders"
    export_filters = _sidebar_view_filters(request)
    navigation = sidebar_navigation(
        modes,
        mode,
        export_filters,
        sort=_sidebar_sort(request),
        sorts=SIDEBAR_SORTS,
        sortable=SORTABLE_SIDEBARS,
    )
    for scope in modes[mode][3]:
        export_filters.pop(scope, None)
    today = timezone.localdate().isoformat()
    return {
        **navigation,
        "library_root_url": request.path,
        "sidebar_date_path": (today[:4], today[:7], today) if mode == "crawls" and not navigation["sidebar_active_scope"] else (),
        "sidebar_entries_template": _sidebar_template(mode),
        "sidebar_add_label": "New importer" if mode == "importers" else "",
        "sidebar_tree_navigation": mode in {"folders", "domains"} or mode in adapters,
        "sidebar_url": reverse("public-sidebar" if public else "admin-sidebar"),
        "sidebar_add_actions": adapters[mode][1](request) if mode in adapters else [],
        "sidebar_export_urls": build_snapshot_export_urls(export_filters, api=public, request=request),
        **sidebar_page(request, mode=mode, public=public, folder_tree=folder_tree, adapters=adapters),
    }


def sidebar_page(request, *, mode, public=False, folder_tree=None, adapters=None):
    sort = _sidebar_sort(request) if mode in SORTABLE_SIDEBARS else None
    page_request = SidebarPage(request, mode, sort=sort, public=public)
    term, parent, cursor = page_request.term, page_request.parent, page_request.cursor
    entries, folders, next_key = [], [], None
    member = request.user.is_authenticated and (public or not request.user.is_superuser)
    snapshots = public_snapshots_queryset(Snapshot.objects.all()) if public else Snapshot.objects.all()
    if member:
        snapshots = discoverable_snapshots_queryset(request, Snapshot.objects.all()) if public else scoped_records(request.user, snapshots)
    page_key = None
    if not public and mode in ("tags", "domains") and not (term or parent or cursor):
        # Switching scope only changes the selected entry. Reuse the bounded
        # first page, including representative favicons, across those clicks.
        page_key = snapshot_list_key(request, snapshots.db, "sidebar", mode, sort)
        if page := read_snapshot_list(page_key):
            selected = request.GET.get(SIDEBAR_SCOPES[mode])
            for entry in page["sidebar_entries"]:
                entry["selected"] = entry["filter_value"] == selected
            return page
    snapshot_admin_url = reverse("admin:core_snapshot_changelist") if mode in ("tags", "domains") and not public else ""
    if mode in OBJECT_SIDEBAR_MODES:
        if adapters is None:
            adapters = _object_sidebar_adapters(request, public)
        if mode not in adapters:
            raise PermissionDenied
        entries, next_key = adapters[mode][0](request, term=term, parent=parent, cursor=cursor, limit=INITIAL_FOLDER_PAGE_SIZE)
        filters = _sidebar_view_filters(request)
        # A click chooses one sidebar entry. The remaining search, sort and
        # explicit non-sidebar filters keep their current values.
        for scope in (*SIDEBAR_SCOPES.values(), *(scope for _, _, _, scopes in OBJECT_SIDEBAR_MODES.values() for scope in scopes)):
            filters.pop(scope, None)
        filters["sidebar"] = mode
        if sort and sort != "count":
            filters["sidebar_sort"] = sort
        for entry in entries:
            if scope := entry.get("scope"):
                scope_filters = filters.copy()
                scope_filters[scope] = entry["filter_value"]
                scope_filters[f"{scope}_label"] = entry["name"]
                entry["url"] = "?" + scope_filters.urlencode()
                entry["selected"] = request.GET.get(scope) == entry["filter_value"]
                entry["export_urls"] = build_snapshot_export_urls(scope_filters, request=request)
    elif mode == "tags":
        tags = Tag.objects.all()
        if term:
            tags = tags.filter(name__icontains=term)
        if sort == "name":
            membership = _tag_snapshot_memberships()
            if public or member:
                membership = membership.filter(snapshot__in=snapshots) if member else membership.filter(snapshot__permissions="public")
            tags = tags.annotate(has_snapshots=Exists(membership), sort_name=Lower("name")).order_by("sort_name", "pk")
            if public or member:
                tags = tags.filter(has_snapshots=True)
            if cursor:
                tags = tags.filter(Q(sort_name__gt=cursor[0]) | Q(sort_name=cursor[0], pk__gt=cursor[1]))
            rows = list(tags.only("id", "name")[: SIDEBAR_PAGE_SIZE + 1])
            if len(rows) > SIDEBAR_PAGE_SIZE:
                last = rows[SIDEBAR_PAGE_SIZE - 1]
                next_key = [last.sort_name, last.pk]
        else:
            rows, next_key = ranked_tags_page(
                tags,
                public=public,
                sort=sort,
                cursor=cursor,
                limit=SIDEBAR_PAGE_SIZE,
                scope=snapshots if member else None,
            )
        for tag in rows[:SIDEBAR_PAGE_SIZE]:
            params = {"sidebar": mode, "tag": tag.pk, "tag_label": tag.name}
            if sort != "count":
                params["sidebar_sort"] = sort
            url = "?" + urlencode(params)
            entries.append(
                {
                    "id": tag.pk,
                    "name": tag.name,
                    "filter_value": str(tag.pk),
                    "rename_url": reverse("admin:core_tag_rename", args=[tag.pk]) if not public else "",
                    "delete_tag_url": reverse("admin:core_tag_delete", args=[tag.pk]) if not public else "",
                    "delete_snapshots_url": snapshot_admin_url + url + "#delete-snapshots"
                    if snapshot_admin_url and tag.has_snapshots
                    else "",
                    "style": tag_color_style(tag.name),
                    "url": url,
                    "selected": request.GET.get("tag") == str(tag.pk),
                },
            )
    elif mode == "domains":
        if parent:
            choices, next_key = cast(SnapshotQuerySet, snapshots).domain_children_page(
                parent,
                sort={"name": "domain", "count": "-count", "newest": "-newest", "size": "-size"}[sort or "name"],
                cursor=cursor,
                limit=DOMAIN_SIDEBAR_PAGE_SIZE,
            )
        else:
            choices, next_key = ranked_domains_page(
                snapshots,
                term,
                public=public,
                sort=sort,
                cursor=cursor,
                limit=DOMAIN_SIDEBAR_PAGE_SIZE,
                member=member,
            )
        ids = cast(SnapshotQuerySet, snapshots).domain_representative_ids(key for scope, key in choices.values())
        roots = dict(snapshots.filter(pk__in=ids.values()).values_list("pk", "reversed_domain"))
        results = defaultdict(list)
        for result in favicon_results().filter(snapshot_id__in=roots if not parent else []):
            results[result.snapshot_id].append(result)
        for name, (scope, key) in choices.items():
            root_id = ids.get(key)
            if root_id is None or roots.get(root_id) != key:
                continue
            params = {"sidebar": mode, "domain": scope, "domain_label": name}
            if sort != "count":
                params["sidebar_sort"] = sort
            url = "?" + urlencode(params)
            favicon = snapshot_favicon_data(root_id, results[root_id], request=request, url=f"https://{name}")
            entries.append(
                {
                    **domain_row_data(name, parent=parent),
                    "name": name,
                    "filter_value": scope,
                    "url": url,
                    "delete_snapshots_url": snapshot_admin_url + url + "#delete-snapshots" if snapshot_admin_url else "",
                    "selected": request.GET.get("domain") == scope,
                    "favicon": favicon["url"] if favicon else "",
                    "favicon_fallbacks": favicon["fallbacks"] if favicon else "",
                },
            )
    else:
        # Reuse a page's already-loaded picker/breadcrumb tree. Standalone
        # admin sidebar requests still fetch only the indexed sibling page.
        if folder_tree is None and (public or member):
            folder_tree = (
                Folder.tree(public=True, request=request)
                if public
                else Folder.tree(folders=scoped_records(request.user, Folder.objects.all()))
            )
        folders, by_id, next_key = page_request.folders(
            Folder.objects.all(),
            folder_tree=folder_tree,
            selected=request.GET.get("folder"),
            matches=Folder.objects.matching_name(term) if term and folder_tree is None else None,
            limit=SIDEBAR_PAGE_SIZE,
            initial_limit=INITIAL_FOLDER_PAGE_SIZE,
        )
        export_filters = _sidebar_view_filters(request)
        # Read grants include public folders. Resolve writable destinations
        # once for this page, not once per menu or drag target.
        writable = None
        if member and not public:
            writable = set(scoped_records(request.user, Folder.objects.filter(pk__in=by_id), "change").values_list("pk", flat=True))
        for folder in by_id.values():
            folder.can_write = not public and (writable is None or folder.pk in writable)
            path = folder.path_parts(by_id)
            folder.level = len(path) - 1
            folder.path_label = " / ".join(path)
            export_filters["folder"] = str(folder.pk)
            folder.export_urls = build_snapshot_export_urls(export_filters, api=public, request=request)
    page = page_request.context(entries, next_key, folders=folders)
    save_snapshot_list(page_key, page)
    return page


@never_cache
@require_GET
def sidebar_view(request, *, public=False):
    if public:
        if not request.user.is_authenticated and not get_request_config(request).PUBLIC_INDEX:
            raise PermissionDenied
    elif not can_view_snapshots(request):
        raise PermissionDenied
    mode = request.GET.get("sidebar", "folders")
    adapters = _object_sidebar_adapters(request, public)
    if mode not in SIDEBAR_SCOPES and mode not in adapters:
        return JsonResponse({"error": "Invalid sidebar mode"}, status=400)
    try:
        context = sidebar_page(request, mode=mode, public=public, adapters=adapters)
    except (ValueError, signing.BadSignature):
        return JsonResponse({"error": "Invalid sidebar cursor"}, status=400)
    return sidebar_response(
        request,
        context,
        _sidebar_template(mode),
        folder_tree=context["sidebar_folder_tree"],
        folder_readonly=public,
        sidebar_mode=mode,
        sidebar_object_icon=OBJECT_SIDEBAR_MODES[mode][2] if mode in adapters else "",
        selected_folder=request.GET.get("folder", ""),
    )
