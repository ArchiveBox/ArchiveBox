__package__ = "archivebox.api"

from urllib.parse import quote

from django.http import HttpRequest, HttpResponseRedirect
from django.shortcuts import redirect
from django.urls import path
from django.urls.resolvers import RoutePattern, URLResolver
from django.views.generic.base import RedirectView

from archivebox.core.routes_util import build_web_url


class APIURLResolver(URLResolver):
    """Load the namespaced API when resolving or reversing its own URLs."""

    def _populate(self):
        # Django recursively populates every child even when the parent only
        # needs this namespace's prefix. Avoid compiling all Ninja schemas for
        # an unrelated admin reverse(). Requests/checks read url_patterns, and
        # namespace metadata below explicitly loads them before it is needed.
        if "url_patterns" in self.__dict__:
            super()._populate()

    @property
    def reverse_dict(self):
        _ = self.url_patterns
        return super().reverse_dict

    @property
    def namespace_dict(self):
        _ = self.url_patterns
        return super().namespace_dict

    @property
    def app_dict(self):
        _ = self.url_patterns
        return super().app_dict


def archive_redirect_view(request: HttpRequest, url: str) -> HttpResponseRedirect:
    if request.META.get("QUERY_STRING"):
        url = f"{url}?{request.META['QUERY_STRING']}"
    return redirect(build_web_url(f"/web/{quote(url, safe=':/')}", request=request))


urlpatterns = [
    path("", RedirectView.as_view(url="/api/v1/docs")),
    path("archive/<path:url>", archive_redirect_view, name="api-archive-redirect"),
    path("v1/", RedirectView.as_view(url="/api/v1/docs")),
    APIURLResolver(RoutePattern("v1/"), "archivebox.api.v1_api", app_name="ninja", namespace="api-1"),
    path("v1", RedirectView.as_view(url="/api/v1/docs")),
]
