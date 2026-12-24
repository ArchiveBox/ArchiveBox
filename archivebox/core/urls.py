__package__ = "archivebox.core"

from importlib.util import find_spec

from django.conf import settings
from django.urls import path, re_path, include
from django.views.generic.base import RedirectView, TemplateView
from django.http import HttpRequest, HttpResponseRedirect

from archivebox.misc.serve_static import serve_static

from archivebox.core.admin_site import archivebox_admin
from archivebox.auth.views import InvitationView
from archivebox.api.webhook_views import legacy_model_redirect
from archivebox.core.sidebar import sidebar_view
from archivebox.core.organizations import edit_folder, organization, organizations
from archivebox.core.staticfiles import admin_js_catalog, plugin_icon
from archivebox.core.health import HealthCheckView
from archivebox.core.views import (
    HomepageView,
    SnapshotView,
    SnapshotPathView,
    SnapshotReplayView,
    SnapshotReplayAuthView,
    OriginalDomainReplayView,
    PublicIndexView,
    edit_snapshot,
    AddView,
    WebAddView,
)
from archivebox.progressmonitor.views import live_progress_view
from archivebox.search.fields import field_page, suggestions
from archivebox.search.views import public_snapshot_search_stream_view
from archivebox.plugins.discovery import get_plugin_apps
from archivebox.plugins.host import host
from archivebox.config.rule_views import persona_exclusions, url_rules_preview


def legacy_rules_redirect(request, suffix=""):
    """Keep old admin bookmarks and POST clients on the same native rules view."""
    target = request.get_full_path().replace("/admin/webhooks/", "/admin/rules/", 1)
    return HttpResponseRedirect(target, preserve_request=True)


urlpatterns = [
    path("accounts/invite/<uidb64>/<token>/", InvitationView.as_view(), name="invitation"),
    path("admin/storage/setup/", include("archivebox.storage.urls")),
    path("admin/core/snapshot/sidebar/", archivebox_admin.admin_view(sidebar_view), name="admin-sidebar"),
    path("public/sidebar/", sidebar_view, {"public": True}, name="public-sidebar"),
    path("admin/machine/url-rules/preview/", url_rules_preview, name="config-url-rules-preview"),
    path("admin/machine/url-rules/exclusions/", archivebox_admin.admin_view(persona_exclusions), name="config-persona-exclusions"),
    re_path(r"^static/plugin-icons/(?P<plugin>[a-z0-9_]+)/(?P<fingerprint>[a-f0-9]{20})\.svg$", plugin_icon, name="plugin-icon"),
    re_path(r"^static/v/(?P<version>[\w.+-]+)/admin/jsi18n\.js$", admin_js_catalog),
    re_path(r"^static/v/(?P<version>[\w.+-]+)/(?P<path>.*)$", serve_static),
    re_path(r"^static/(?P<path>.*)$", serve_static),
    path("favicon.ico", serve_static, {"path": "favicon.ico"}),
    path("docs/", RedirectView.as_view(url="https://github.com/ArchiveBox/ArchiveBox/wiki"), name="Docs"),
    *(route for app in get_plugin_apps().values() if (routes := getattr(app, "get_urlpatterns", None)) for route in routes(host)),
    path("admin/importers/", include("archivebox.importers.urls")),
    path("admin/rules/", include("archivebox.api.webhook_urls")),
    re_path(r"^admin/api/outboundwebhook(?:/(?P<suffix>.*))?$", legacy_model_redirect),
    re_path(r"^admin/webhooks/(?P<suffix>.*)$", legacy_rules_redirect),
    path("admin/domains/", include("archivebox.domains.urls")),
    path("public/organizations/", organizations, name="organizations"),
    path("public/organizations/<int:pk>/", organization, name="organization"),
    re_path(r"^public/folder/(?P<folder_id>[0-9a-fA-F]{32})/$", edit_folder, name="edit-folder"),
    path("public/search-field/", field_page, name="search-field"),
    path("public/search-suggestions/", suggestions, name="search-suggestions"),
    path("public/search-stream/", public_snapshot_search_stream_view, name="public-search-stream"),
    re_path(r"^public/snapshot/(?P<snapshot_id>[0-9a-fA-F]{32})/$", edit_snapshot, name="edit-snapshot"),
    path("public/", PublicIndexView.as_view(), name="public-index"),
    path("public.html", RedirectView.as_view(url="/public/"), name="public-index-html"),
    path("archive/", RedirectView.as_view(url="/")),
    path("archive/<path:path>", SnapshotView.as_view(), name="Snapshot"),
    re_path(r"^snapshot\/(?P<snapshot_id>[0-9a-fA-F-]{8,36})(?:\/(?P<path>.*))?$", SnapshotReplayView.as_view(), name="snapshot-replay"),
    re_path(r"^original\/(?P<domain>[^/]+)(?:\/(?P<path>.*))?$", OriginalDomainReplayView.as_view(), name="original-replay"),
    re_path(r"^web/(?P<url>(?!\d{4}(?:\d{2})?(?:\d{2})?(?:/|$)).+)$", WebAddView.as_view(), name="web-add"),
    re_path(
        r"^(?P<username>[^/]+)/(?P<date>\d{4}(?:\d{2})?(?:\d{2})?)/(?P<url>https?://.*)$",
        SnapshotPathView.as_view(),
        name="snapshot-path-url",
    ),
    re_path(
        r"^(?P<username>[^/]+)/(?P<date>\d{4}(?:\d{2})?(?:\d{2})?)/(?P<domain>[^/]+)(?:/(?P<snapshot_id>[0-9a-fA-F-]{8,36})(?:/(?P<path>.*))?)?$",
        SnapshotPathView.as_view(),
        name="snapshot-path",
    ),
    re_path(r"^(?P<username>[^/]+)/(?P<url>https?://.*)$", SnapshotPathView.as_view(), name="snapshot-path-url-nodate"),
    re_path(
        r"^(?P<username>[^/]+)/(?P<domain>[^/]+)(?:/(?P<snapshot_id>[0-9a-fA-F-]{8,36})(?:/(?P<path>.*))?)?$",
        SnapshotPathView.as_view(),
        name="snapshot-path-nodate",
    ),
    path("admin/core/snapshot/add/", RedirectView.as_view(url="/add/")),
    path("admin/core/snapshot/replay-auth/", SnapshotReplayAuthView.as_view(), name="snapshot-replay-auth"),
    path("add/", AddView.as_view(), name="add"),
    # Polling contract: read-only DB/cache, <100 ms, no archive/persona file I/O
    # or reconciliation. Keep this route on the shared live_progress_view.
    path("progress.json", live_progress_view, name="live_progress"),
    path(
        "admin/activity/",
        archivebox_admin.admin_view(TemplateView.as_view(template_name="progressmonitor/activity.html")),
        name="admin-activity",
    ),
    path("admin/", archivebox_admin.urls),
    path("api/", include("archivebox.api.urls"), name="api"),
    path("health/", HealthCheckView.as_view(), name="healthcheck"),
    path("error/", lambda request: _raise_test_error(request)),
    path("index.html", RedirectView.as_view(url="/")),
    path("", HomepageView.as_view(), name="Home"),
]


# Keep auth routes ahead of the general archive path patterns.
if settings.ALLAUTH_ENABLED:
    urlpatterns.insert(0, path("accounts/", include("allauth.urls")))
else:
    urlpatterns[:0] = [
        path("accounts/login/", RedirectView.as_view(url="/admin/login/", query_string=True)),
        path("accounts/", include("django.contrib.auth.urls")),
    ]


def _raise_test_error(_request: HttpRequest):
    raise ZeroDivisionError("Intentional test error route")


if getattr(settings, "DEBUG_TOOLBAR", False):
    urlpatterns += [path("__debug__/", include("debug_toolbar.urls"))]

if getattr(settings, "DEBUG_REQUESTS_TRACKER", False) and find_spec("requests_tracker"):
    urlpatterns += [path("__requests_tracker__/", include("requests_tracker.urls"))]
