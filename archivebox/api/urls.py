__package__ = "archivebox.api"

from urllib.parse import quote

from django.http import HttpRequest, HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import path
from django.urls.resolvers import RoutePattern, URLResolver
from django.views.generic.base import RedirectView

from archivebox.core.routes_util import build_web_url


def archive_redirect_view(request: HttpRequest, url: str) -> HttpResponseRedirect:
    if request.META.get("QUERY_STRING"):
        url = f"{url}?{request.META['QUERY_STRING']}"
    return redirect(build_web_url(f"/web/{quote(url, safe=':/')}", request=request))


urlpatterns = [
    path("", RedirectView.as_view(url="/api/v1/docs")),
    path("archive/<path:url>", archive_redirect_view, name="api-archive-redirect"),
    path("v1/", RedirectView.as_view(url="/api/v1/docs")),
    # A namespaced resolver lets Django reverse admin URLs without importing
    # every API schema. API requests and api-1 reversals load the same routes
    # through Django's normal URLConf cache when they are actually needed.
    URLResolver(RoutePattern("v1/"), "archivebox.api.v1_api", app_name="ninja", namespace="api-1"),
    path("v1", RedirectView.as_view(url="/api/v1/docs")),
]
