__package__ = "archivebox.api"


from io import StringIO
import logging
from functools import lru_cache
from typing import Any
from traceback import format_exception
from contextlib import redirect_stdout, redirect_stderr

from django.http import HttpRequest, HttpResponse
from django.core.exceptions import ObjectDoesNotExist, EmptyResultSet, PermissionDenied, SuspiciousOperation
from django.contrib.auth.models import User

from ninja import NinjaAPI, Swagger
from ninja.openapi.schema import OpenAPISchema

# TODO: explore adding https://eadwincode.github.io/django-ninja-extra/

from archivebox.config import VERSION
from archivebox.config.version import get_COMMIT_HASH

from archivebox.api.auth import API_AUTH_METHODS
from archivebox.api.models import APIToken


COMMIT_HASH = get_COMMIT_HASH() or "unknown"

html_description = f"""
<h3>Welcome to your ArchiveBox server's REST API <code>[v1 ALPHA]</code> homepage!</h3>
<br/>
<i><b>WARNING: This API is still in an early development stage and may change!</b></i>
<br/>
<ul>
<li>⬅️ Manage your server: <a href="/admin/api/"><b>Setup API Keys</b></a>, <a href="/admin/">Go to your Server Admin UI</a>, <a href="/">Go to your Snapshots list</a> 
<li>💬 Ask questions and get help here: <a href="https://zulip.archivebox.io">ArchiveBox Chat Forum</a></li>
<li>🐞 Report API bugs here: <a href="https://github.com/ArchiveBox/ArchiveBox/issues">Github Issues</a></li>
<li>📚 ArchiveBox Documentation: <a href="https://github.com/ArchiveBox/ArchiveBox/wiki">Github Wiki</a></li>
<li>📜 See the API source code: <a href="https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/api"><code>archivebox/api/</code></a></li>
</ul>
<small>Served by ArchiveBox v{VERSION} (<a href="https://github.com/ArchiveBox/ArchiveBox/commit/{COMMIT_HASH}"><code>{COMMIT_HASH[:8]}</code></a>), API powered by <a href="https://django-ninja.dev/"><code>django-ninja</code></a>.</small>
"""


def register_urls(api: NinjaAPI) -> NinjaAPI:
    from archivebox.plugins.discovery import plugin_modules

    for module in plugin_modules("api").values():
        for prefix, router in module.routers:
            api.add_router(prefix, router)
    api.add_router("", "archivebox.mcp.views.router")
    api.add_router("", "archivebox.api.v1_config.router")
    api.add_router("", "archivebox.api.v1_list.router")
    api.add_router("/auth/", "archivebox.api.v1_auth.router")
    api.add_router("/core/", "archivebox.exports.api.router")
    api.add_router("/core/", "archivebox.api.v1_core.router")
    api.add_router("/crawls/", "archivebox.api.v1_crawls.router")
    api.add_router("/cli/", "archivebox.api.v1_cli.router")
    api.add_router("/machine/", "archivebox.api.v1_machine.router")
    api.add_router("/personas/", "archivebox.api.v1_personas.router")
    api.add_router("/importers/", "archivebox.api.v1_importers.router")
    return api


class NinjaAPIWithIOCapture(NinjaAPI):
    def get_openapi_schema(self, *, path_prefix: str | None = None, path_params: dict[str, Any] | None = None) -> OpenAPISchema:
        prefix = path_prefix if path_prefix is not None else self.get_root_path(path_params or {})
        return self._schema_for_prefix(prefix)

    @lru_cache(maxsize=8)
    def _schema_for_prefix(self, path_prefix: str) -> OpenAPISchema:
        # Routes are registered at startup. Server discovery can reuse their
        # schema while preserving distinct URL prefixes for mounted instances.
        return super().get_openapi_schema(path_prefix=path_prefix)

    def create_temporal_response(self, request: HttpRequest) -> HttpResponse:
        stdout, stderr = StringIO(), StringIO()

        with redirect_stderr(stderr):
            with redirect_stdout(stdout):
                setattr(request, "stdout", stdout)
                setattr(request, "stderr", stderr)

                response = super().create_temporal_response(request)

        # Disable caching of API responses entirely
        response["Cache-Control"] = "no-store"

        # Add debug stdout and stderr headers to response
        response["X-ArchiveBox-Stdout"] = stdout.getvalue().replace("\n", "\\n")[:200]
        response["X-ArchiveBox-Stderr"] = stderr.getvalue().replace("\n", "\\n")[:200]
        # response['X-ArchiveBox-View'] = self.get_openapi_operation_id(request) or 'Unknown'

        # Add Auth Headers to response
        api_token_attr = request.__dict__.get("_api_token")
        api_token = api_token_attr if isinstance(api_token_attr, APIToken) else None
        token_expiry = api_token.expires.isoformat() if api_token and api_token.expires else "Never"

        response["X-ArchiveBox-Auth-Method"] = str(request.__dict__.get("_api_auth_method", "None"))
        response["X-ArchiveBox-Auth-Expires"] = token_expiry
        response["X-ArchiveBox-Auth-Token-Id"] = str(api_token.id) if api_token else "None"
        response["X-ArchiveBox-Auth-User-Id"] = str(request.user.pk) if request.user.pk else "None"
        response["X-ArchiveBox-Auth-User-Username"] = request.user.username if isinstance(request.user, User) else "None"

        return response


api = NinjaAPIWithIOCapture(
    title="ArchiveBox API",
    description=html_description,
    version=VERSION,
    auth=API_AUTH_METHODS,
    urls_namespace="api-1",
    docs=Swagger(settings={"persistAuthorization": True}),
)
api = register_urls(api)
urls = api.urls
urlpatterns = urls[0]


@api.exception_handler(Exception)
def generic_exception_handler(request, err):
    status = 503
    if isinstance(err, (ObjectDoesNotExist, EmptyResultSet, PermissionDenied)):
        status = 404
    elif isinstance(err, SuspiciousOperation):
        # Preserve Django's bad-request semantics, including oversized bodies.
        status = 400

    logging.getLogger(__name__).log(
        logging.WARNING if status == 404 else logging.ERROR,
        "API request failed: %s",
        type(err).__name__,
        exc_info=(type(err), err, err.__traceback__),
        extra={"request": request, "status_code": status},
    )

    return api.create_response(
        request,
        {
            "succeeded": False,
            "message": f"{err.__class__.__name__}: {err}",
            "errors": [
                "".join(format_exception(err)),
            ],
        },
        status=status,
    )
