"""Server-owned operator menu and permission-scoped value completion."""

from typing import cast
from datetime import date, timedelta
from urllib.parse import urlsplit

from django.contrib.admin.options import IncorrectLookupParameters
from django.urls import reverse
from django.db.models import Case, Exists, OuterRef, When
from django.db.models.functions import Coalesce

from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from archivebox.config.common import get_request_config
from archivebox.core.domain_grouping import domain_authority_from_key
from archivebox.core.models import ArchiveResult, Folder, Snapshot, Tag, SnapshotQuerySet
from archivebox.core.permissions import can_view_snapshots, discoverable_snapshots_queryset, is_admin_user, is_superuser, scoped_records
from django_search_query_language import literal_pattern, substring
from archivebox.search.language import ALIASES, FILETYPE_EXTENSIONS


def snapshot_plugin_choices():
    from archivebox.plugins.discovery import get_plugin_catalog

    return sorted(name for name, plugin in get_plugin_catalog().items() if plugin.filter_hooks("Snapshot"))


@never_cache
@require_GET
def field_page(request):
    if not request.user.is_authenticated and not get_request_config(request, resolve_plugins=False).PUBLIC_INDEX:
        return HttpResponseForbidden()
    return render(request, "search/standalone.html", {"admin_target": request.GET.get("target") == "admin"})


@never_cache
@require_GET
def suggestions(request):
    if not request.user.is_authenticated and not get_request_config(request, resolve_plugins=False).PUBLIC_INDEX:
        return HttpResponseForbidden()
    key = request.GET.get("operator", "")
    key = ALIASES.get(key, key)
    # Literal choices and folder names have no Snapshot dependency. Still
    # validate the target and its model permissions before returning them.
    needs_scope = key not in {"folder", "filetype", "after", "before", "bookmarked"}
    scope = Snapshot.objects.all().order_by()
    if needs_scope:
        scope = discoverable_snapshots_queryset(request, scope)
    list_url = request.GET.get("search_url", "")
    public = not is_admin_user(request)
    if list_url:
        from archivebox.core.admin_site import archivebox_admin
        from archivebox.search.views import snapshot_view_scope

        path = urlsplit(list_url).path
        if path == reverse("public-index"):
            public = True
            if needs_scope:
                scope = snapshot_view_scope(request, list_url)
        elif path in (reverse("admin:core_snapshot_changelist"), reverse("admin:grid")):
            model_admin = archivebox_admin.get_model_admin(Snapshot)
            if not can_view_snapshots(request):
                return HttpResponseForbidden()
            try:
                if needs_scope:
                    scope = snapshot_view_scope(request, list_url, model_admin=model_admin)
            except IncorrectLookupParameters:
                return JsonResponse({"values": []}, status=400)
        else:
            return JsonResponse({"values": []}, status=400)
    prefix = request.GET.get("prefix", "")[:256]

    def choices(qs, field):
        if prefix:
            qs = qs.filter(substring(field, prefix))
        return list(qs.exclude(**{field: ""}).order_by(field).values_list(field, flat=True).distinct()[:12])

    if not public and is_admin_user(request) and can_view_snapshots(request):
        from archivebox.plugins.discovery import get_plugin_app
        from archivebox.search.language import plugin_operators

        if definition := plugin_operators().get(key):
            plugin = definition[0]
            suggest = getattr(get_plugin_app(plugin.name), "search_suggestions", None)
            if suggest and get_request_config(request, resolve_plugins=True).get(plugin.enabled_key, True):
                return JsonResponse({"values": suggest(key, prefix)})

    if key == "tags":
        values = choices(Tag.objects.filter(Exists(scope.filter(tags=OuterRef("pk")))), "name")
    elif key == "folder":
        if not public and request.user.has_perm("core.view_folder"):
            folders = scoped_records(request.user, Folder.objects.all())
            values = [choice["name"] for choice in folders.picker_page(limit=20, term=prefix)]
        else:
            folders = Folder.tree(public=True, path_pattern=literal_pattern(prefix), request=request)
            values = [folder.path_label for folder in folders[:20]]
    elif key == "plugins":
        names = [name for name in snapshot_plugin_choices() if literal_pattern(prefix).search(name)]
        if not public and is_superuser(request) and not list_url:
            values = names
        else:
            # Probe the plugin index and stop at the first visible success.
            # DISTINCT over all matching archive results delayed completions on
            # large collections. A low-cardinality status index can likewise
            # walk most of the collection before hitting a rare plugin.
            visible = ArchiveResult.objects.filter(
                Exists(scope.filter(pk=OuterRef("snapshot_id"))),
                Case(When(status="succeeded", then=True), default=False),
            )
            values = []
            for name in names:
                if visible.filter(plugin=name).exists():
                    values.append(name)
                    if len(values) == 12:
                        break
    elif key == "owner":
        # Transfers leave the original crawl intact. Match owner_predicate
        # so a visible snapshot cannot disclose the previous owner's name.
        values = choices(scope.annotate(owner_name=Coalesce("owner__username", "crawl__created_by__username")), "owner_name")
    elif key in ("title", "status", "permissions"):
        values = choices(scope.filter(**{key + "__isnull": False}), key)
    elif key == "domain":
        hosts = scope.exclude(reversed_domain="")
        if prefix:
            hosts = hosts.filter(cast(SnapshotQuerySet, hosts).domain_rule_q("icontains", prefix))
        keys = hosts.order_by("reversed_domain").values_list("reversed_domain", flat=True).distinct()[:12]
        values = [domain_authority_from_key(k) for k in keys]
    elif key in ("url", "linksto", "linkedfrom"):
        values = choices(scope, "url")
    elif key in ("after", "before", "bookmarked"):
        today = date.today()
        values = [str(today), str(today - timedelta(days=1)), today.strftime("%Y-%m"), str(today.year), str(today.year - 1)]
    elif key == "filetype":
        values = ["html", "png", "pdf", "jpg", *FILETYPE_EXTENSIONS, "mp4", "webp", "json", "txt", "warc", "gz"]
    else:
        values = []
    return JsonResponse({"values": [v for v in values if v and (key == "domain" or literal_pattern(prefix).search(v))]})
