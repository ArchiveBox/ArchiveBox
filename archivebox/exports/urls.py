from archivebox.config.common import get_request_config
from django.urls import path

from .views import snapshot_export_job_view, snapshot_export_jobs_view, snapshot_export_view

urlpatterns = [
    path("export.<str:format>", snapshot_export_view, name="core_snapshot_export"),
    path("export-jobs/", snapshot_export_jobs_view, name="core_snapshot_export_jobs"),
    path("export-jobs/<str:process_id>/", snapshot_export_job_view, name="core_snapshot_export_job"),
    path(
        "export-jobs/<str:process_id>/download/",
        snapshot_export_job_view,
        {"action": "download"},
        name="core_snapshot_export_download",
    ),
    path("export-jobs/<str:process_id>/cancel/", snapshot_export_job_view, {"action": "cancel"}, name="core_snapshot_export_cancel"),
    path("export-jobs/<str:process_id>/next/", snapshot_export_job_view, {"action": "next"}, name="core_snapshot_export_next"),
]


def build_snapshot_export_urls(filters, *, api=False, request=None) -> dict[str, str]:
    """Export the full snapshot selection using stable, credential-free URLs."""
    from archivebox.exports.export_formats import EXPORT_FORMATS
    from archivebox.exports.queryset import normalize_export_query, snapshot_admin_sort
    from archivebox.search.config import get_search_mode
    from archivebox.search.query import SNAPSHOT_PROVENANCE_SCOPES
    from django.urls import reverse

    query = normalize_export_query(filters)
    if query.get("q") and request is not None:
        query["search_mode"] = get_search_mode(query.get("search_mode") or "query", config=get_request_config(request))
    if request is not None and not api and query.get("o"):
        ordering = snapshot_admin_sort(query["o"], request=request)
        query.pop("o")
        if ordering:
            query["sort"] = ",".join([*ordering, "-id"])
    if api:
        query["public_only"] = "1"
        if not query.get("sort"):
            query["sort"] = "-bookmarked_at,-created_at,id"
    elif not query.get("sort") and not query.get("o") and not query.get("folder"):
        query["sort"] = "-created_at,-id"
    route = "api-1:snapshot_export" if api else "admin:core_snapshot_export"
    suffix = "?" + query.urlencode() if query else ""
    # A sidebar may build one set of these URLs per row. Within one
    # request the reversed format paths are fixed; only the suffix varies.
    cached_paths = request.__dict__.setdefault("_snapshot_export_route_paths", {}) if request is not None else {}
    paths = cached_paths.get(route)
    if paths is None:
        paths = {format: reverse(route, args=[format]) for format in EXPORT_FORMATS}
        cached_paths[route] = paths
    urls = {format: paths[format] + suffix for format in EXPORT_FORMATS}
    if api:
        urls = {"rss_public": urls.pop("rss"), **urls}
    # Public feeds reject admin-only provenance filters. Never offer a link
    # that would have to drop the selected scope to return a usable feed.
    elif not any(query.get(scope) for scope in SNAPSHOT_PROVENANCE_SCOPES):
        public_query = query.copy()
        public_query["public_only"] = "1"
        urls = {
            "rss": urls.pop("rss"),
            "rss_public": paths["rss"] + "?" + public_query.urlencode(),
            **urls,
        }
    return urls
