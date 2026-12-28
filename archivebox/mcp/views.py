"""Stateless Streamable HTTP transport on the authenticated ArchiveBox API."""

import base64
import json
from io import BytesIO
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.models import User
from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.urls import resolve
from ninja import Router
from ninja.security import django_auth_superuser

from archivebox.api.auth import BearerTokenAuth, HeaderTokenAuth, get_or_create_api_token
from archivebox.core.permissions import is_admin_user, is_superuser
from archivebox.core.routes_util import get_admin_host, host_matches
from . import remote
from .server import LEGACY_VERSIONS, MCPJSONEncoder, MCPServer, _tool_result, api_arguments, validate_arguments


def admin_session(request: HttpRequest):
    # Never fall back to a browser session after an invalid explicit key.
    if not request.user.is_authenticated or "Authorization" in request.headers or "X-ArchiveBox-API-Key" in request.headers:
        return None
    if not host_matches(request.get_host(), get_admin_host(request=request)):
        return None
    return django_auth_superuser(request)


router = Router(tags=["MCP"], auth=[BearerTokenAuth(), HeaderTokenAuth(), admin_session])


class HTTPMCPServer(MCPServer):
    """A request belongs to exactly one collection and one administrator."""

    http = True

    def __init__(self, request: HttpRequest):
        super().__init__(remote_only=True)
        self.request = request

    def handle_tools_call(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments", {})
        tool = next((item for item in self.get_public_tool_definitions() if item["name"] == name), None)
        if not isinstance(name, str) or not tool or not isinstance(args, dict):
            raise ValueError("Use tools/list for available tools and arguments.")
        validate_arguments(tool["inputSchema"], args)
        if name == "help":
            text, records = self.help(**args)
            return _tool_result(name, exit_code=0, stdout=text, records=records, is_error=False)
        result = self.call_api(**api_arguments(name, args))
        failed = isinstance(result, dict) and result.get("success") is False
        return _tool_result(name, exit_code=int(failed), records=[result], is_error=failed)

    def call_api(self, path: str, fields: dict, method="GET"):
        from archivebox.api.v1_api import api

        endpoint, query, body = remote.operation(api.get_openapi_schema(), path, method, fields)
        # Route directly through the registered Ninja view. This retains its
        # authorization and schema checks without sending the key over a second
        # network connection or trusting a client-supplied Host for dispatch.
        match = resolve(endpoint)
        if not isinstance(self.request.user, User):
            raise ValueError("An administrator is required.")
        token = getattr(self.request, "_api_token", None) or get_or_create_api_token(self.request.user)
        if token is None:
            raise ValueError("An administrator API key is required.")
        data = json.dumps(body).encode() if body is not None else b""
        request = WSGIRequest(
            {
                "REQUEST_METHOD": method,
                "PATH_INFO": endpoint,
                "QUERY_STRING": urlencode(query or {}, doseq=True),
                "CONTENT_TYPE": "application/json",
                "CONTENT_LENGTH": str(len(data)),
                "HTTP_HOST": self.request.get_host(),
                "HTTP_AUTHORIZATION": f"Bearer {token.token}",
                "wsgi.url_scheme": self.request.scheme,
                "wsgi.input": BytesIO(data),
            },
        )
        request.user = self.request.user
        request.resolver_match = match
        response = match.func(request, *match.args, **match.kwargs)
        try:
            if response.status_code == 204:
                return {}
            if not 200 <= response.status_code < 300:
                if (
                    path in {"/api/v1/config", "/api/v1/agent/session"}
                    and response.status_code in {400, 404, 503}
                    and "application/json" in response.get("Content-Type", "")
                ):
                    detail = json.loads(response.content).get("detail")
                    if isinstance(detail, str):
                        raise ValueError(detail)
                raise ValueError(f"ArchiveBox returned HTTP {response.status_code}. Check help for this operation.")
            if response.streaming or "application/json" not in response.get("Content-Type", ""):
                raise ValueError("Choose a JSON API endpoint.")
            return json.loads(response.content)
        finally:
            response.close()


@router.post("/mcp", summary="ArchiveBox MCP (Streamable HTTP)")
def mcp(request: HttpRequest):
    # Browser requests require the admin origin and Django's session CSRF
    # checks. Native MCP clients normally send only their Bearer token.
    # Apply the same staff and active checks to session and key authentication,
    # including discovery and notifications. Local-only tools stay unavailable.
    if not is_admin_user(request) or not is_superuser(request) or getattr(getattr(request, "_api_token", None), "restricted", False):
        return HttpResponse(status=403)
    # Check the target on the operation itself so a stale address cannot
    # dispatch a command to a different collection after a server move.
    collection_id = request.headers.get("X-ArchiveBox-Collection")
    if collection_id and collection_id != settings.ARCHIVEBOX_COLLECTION_ID:
        return HttpResponse(status=409)
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"{request.scheme}://{request.get_host()}":
        return HttpResponse(status=403)
    if request.content_type != "application/json":
        return HttpResponse(status=415)
    try:
        message = json.loads(request.body)
    except ValueError:
        return HttpResponse(status=400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("params", {}), dict):
        return HttpResponse(status=400)
    params = message.get("params", {})
    meta = params.get("_meta", {})
    method = message.get("method")
    version = request.headers.get("MCP-Protocol-Version")
    if not isinstance(meta, dict) or not isinstance(method, str):
        return HttpResponse(status=400)
    # Honor the initialization-based clients still shipped in desktop apps.
    # Modern routing headers must agree with the body before dispatch.
    modern = (
        (version is not None and version not in LEGACY_VERSIONS)
        or method == "server/discover"
        or remote.PROTOCOL in meta
        or remote.CAPABILITIES in meta
    )
    if modern:
        name = request.headers.get("Mcp-Name")
        if name and name.startswith("=?base64?") and name.endswith("?="):
            try:
                name = base64.b64decode(name[9:-2], validate=True).decode()
            except ValueError:
                name = None
        field = {"resources/read": "uri", "tools/call": "name", "prompts/get": "name"}.get(method)
        if (
            not version
            or version != meta.get(remote.PROTOCOL)
            or request.headers.get("Mcp-Method") != method
            or (field and (not name or name != params.get(field)))
        ):
            return JsonResponse(
                {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32020, "message": "MCP header mismatch"}},
                status=400,
            )
    result = HTTPMCPServer(request).handle_request(message)
    if result is None:
        return HttpResponse(status=202)
    status = 200
    if "error" in result:
        code = result["error"]["code"]
        if code != -32022:
            result["error"].pop("data", None)
        if modern:
            status = 404 if code == -32601 else 400 if code in {-32022, -32602, -32600} else 500
    return JsonResponse(result, status=status, encoder=MCPJSONEncoder, headers={"Cache-Control": "no-store"})
