"""ArchiveBox server connections shared by desktop MCP clients."""

import json
import os
import re
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import NewConnectionError

MCP_PATH = "/api/v1/mcp"
PROTOCOL_VERSION = "2026-07-28"
PROTOCOL = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
_http = local()


def server_dir() -> Path:
    return Path.home() / ".config/archivebox/mcp/servers"


def servers() -> list[dict]:
    return [dict(json.loads(path.read_text()), file=path) for path in sorted(server_dir().glob("*.json"))]


def server_at(accounts: list[dict], url: str) -> dict:
    if isinstance(url, str):
        for account in accounts:
            if url.rstrip("/") in account["addresses"]:
                return account
    raise ValueError("Select a saved URL from servers.")


def request(origin: str, path: str, *, method="GET", token="", query=None, body=None, collection_id="") -> dict:
    # Keep TLS connections alive across stdio calls. Each setup thread owns its
    # own session, and only this request receives the selected account's key.
    if not hasattr(_http, "session"):
        _http.session = requests.Session()
        _http.session.trust_env = False
    session = _http.session
    session.cookies.clear()
    headers = {}
    if path == MCP_PATH and isinstance(body, dict):
        headers["Accept"] = "application/json, text/event-stream"
        headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        headers["Mcp-Method"] = body["method"]
        params = body["params"]
        if body["method"] in {"tools/call", "resources/read"}:
            headers["Mcp-Name"] = params.get("name") or params["uri"]
    if collection_id:
        headers["X-ArchiveBox-Collection"] = collection_id
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with session.request(
        method,
        origin + path,
        headers=headers,
        params=query,
        json=body,
        allow_redirects=False,
        timeout=(5, 30),
        stream=True,
    ) as response:
        if path == MCP_PATH and response.status_code in (400, 404) and "application/json" in response.headers.get("Content-Type", ""):
            error = response.json().get("error")
            if isinstance(error, dict):
                raise ValueError(error.get("message", "Invalid MCP request."))
        if not 200 <= response.status_code < 300:
            raise ValueError(f"ArchiveBox returned HTTP {response.status_code}. Check the server address and account permissions.")
        if response.status_code == 204 or (path == MCP_PATH and response.status_code == 202):
            return {}
        if "application/json" not in response.headers.get("Content-Type", ""):
            raise ValueError("Expected an ArchiveBox JSON response.")
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 4 * 1024 * 1024:
                raise ValueError("Response too large. Narrow the query or reduce the limit.")
        return json.loads(data)


def schema(origin: str) -> dict:
    spec = request(origin, "/api/v1/openapi.json")
    if (
        not isinstance(spec, dict)
        or "archivebox" not in spec.get("info", {}).get("title", "").lower()
        or "/api/v1/auth/check_api_token" not in spec.get("paths", {})
    ):
        raise ValueError("Enter an ArchiveBox server address.")
    return spec


def probe(origin: str) -> str | None:
    # Health requests are anonymous. A cookie suffix or matching hostname
    # cannot identify the same collection at two different addresses.
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.head(origin + "/health/", timeout=4, allow_redirects=False)
            if response.status_code == 200 and response.headers.get("X-ArchiveBox-Health") == "OK":
                identity = response.headers.get("X-ArchiveBox-Collection", "")
                if not identity or re.fullmatch("[a-f0-9]{32}", identity):
                    return identity
    except requests.RequestException:
        pass
    return None


def route(addresses: list[str], expected: str | None = None, primary: str = "") -> tuple[str, str]:
    # Probe in parallel, but keep the first reachable URL in the user's order.
    # Completion order would change the saved URL every time aliases race.
    candidates = [
        url
        for url in addresses
        if (expected is None or expected or url == primary) and (not primary.startswith("https:") or url.startswith("https:"))
    ]
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        for url, identity in zip(candidates, pool.map(probe, candidates), strict=True):
            if identity is not None and (expected is None or identity == expected):
                return url, identity
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    raise ValueError("Could not reach this ArchiveBox collection at its saved addresses.")


def discover(addresses: list[str], saved: dict | None = None) -> dict:
    if not isinstance(addresses, list) or not 1 <= len(addresses) <= 32:
        raise ValueError("Enter 1 to 32 server addresses.")
    origins = list(dict.fromkeys(url.strip().rstrip("/") for url in addresses))
    for origin in origins:
        parsed = urlsplit(origin)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or "\\" in origin
            or parsed.scheme not in {"http", "https"}
        ):
            raise ValueError("Enter a server URL including http:// or https:// on each line.")
    # Editing must keep the original collection and HTTPS requirement. A fresh
    # discovery could pick an unrelated server and send it the saved key.
    if saved:
        origin, identity = route(origins, saved["collection_id"], saved["url"])
    else:
        origin, identity = route(origins)
    schema(origin)
    return {"url": origin, "addresses": origins, "collection_id": identity}


def connect(url: str, addresses: list[str], collection_id: str, token: str) -> None:
    origin = url
    if not isinstance(collection_id, str) or origin not in addresses or probe(origin) != collection_id:
        raise ValueError("Check the selected ArchiveBox server again.")
    if not token:
        raise ValueError("Enter an unrestricted superuser API key.")
    account = request(origin, "/api/v1/auth/check_api_token", method="POST", body={"token": token})
    if account.get("success") is not True:
        raise ValueError("Check the API key for this server.")
    transport = check_access(origin, token)
    # Per-server files avoid lost updates between apps. Atomic replacement keeps
    # readers from observing partial credentials. NamedTemporaryFile uses 0600.
    directory = server_dir()
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    # The collection ID survives address changes. Never turn an input URL
    # into a local path, even for servers that have no collection ID yet.
    destination = directory / f"{collection_id or secrets.token_hex(16)}.json"
    for server in servers():
        same = server["collection_id"] == collection_id if collection_id else server["url"] == origin
        if same:
            destination = server["file"]
        elif set(addresses).intersection(server["addresses"]):
            raise ValueError("An address already belongs to a different collection.")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as saved:
        json.dump(
            {
                "addresses": addresses,
                "collection_id": collection_id,
                "url": origin,
                "username": account["username"],
                "token": token,
                "transport": transport,
            },
            saved,
        )
    os.replace(saved.name, destination)


def api_path(path: str, path_params) -> str:
    if path == MCP_PATH or not re.fullmatch(r"/api/v1/[\w/{}.-]+", path) or ".." in path or path.startswith("/api/v1/auth/"):
        raise ValueError("Choose a collection endpoint from help(command='/api/v1/').")
    params = path_params or {}
    if set(params) != set(re.findall(r"{(\w+)}", path)) or any(not re.fullmatch(r"[\w-]+", str(value)) for value in params.values()):
        raise ValueError("Supply each path parameter by name.")
    return re.sub(r"{(\w+)}", lambda match: str(params[match[1]]), path)


def validate_operation(spec: dict, path: str, method: str):
    if method not in {"GET", "PATCH", "POST", "DELETE", "PUT"} or method.lower() not in spec["paths"].get(path, {}):
        raise ValueError("This operation is unavailable. Check help for this server.")


def check_access(origin: str, token: str) -> str:
    # check_api_token also accepts limited snapshot keys. Check the actual
    # permission before creating or replacing a saved connection.
    if MCP_PATH in schema(origin)["paths"]:
        discovery = mcp_request({"url": origin, "token": token}, "server/discover", {})
        if discovery.get("_meta", {}).get("io.modelcontextprotocol/serverInfo", {}).get("name") != "archivebox-mcp":
            raise ValueError("Expected an ArchiveBox MCP server.")
        return "MCP"
    check_legacy_access(origin, token)
    return "REST"


def check_legacy_access(origin: str, token: str):
    # Older servers have no MCP handshake. The folder rule schema contains
    # no records and requires the normal unrestricted superuser API auth.
    request(origin, "/api/v1/core/folders/rules", token=token)


def mcp_request(server: dict, method: str, params: dict) -> dict:
    # ArchiveBox HTTP MCP is stateless. Setup has already verified the endpoint,
    # so each tool call needs precisely one authenticated POST.
    meta = {PROTOCOL: PROTOCOL_VERSION, CAPABILITIES: {}}
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}}
    origin = server["url"]
    try:
        reply = request(origin, MCP_PATH, method="POST", token=server["token"], body=message, collection_id=server.get("collection_id", ""))
    except requests.ConnectionError as exc:
        # Only try another address if no connection was established. A dropped
        # response may mean a write already happened on the primary address.
        if not isinstance(exc, requests.ConnectTimeout) and not isinstance(getattr(exc.args[0], "reason", None), NewConnectionError):
            raise
        alternatives = [url for url in server.get("addresses", []) if url != origin]
        if not alternatives:
            raise
        alternate, _ = route(alternatives, server["collection_id"], origin)
        reply = request(
            alternate,
            MCP_PATH,
            method="POST",
            token=server["token"],
            body=message,
            collection_id=server.get("collection_id", ""),
        )
    if "error" in reply:
        raise ValueError(reply["error"]["message"])
    if reply.get("id") != 1 or not isinstance(reply.get("result"), dict):
        raise ValueError("Invalid ArchiveBox MCP result.")
    return reply["result"]


def operation(spec: dict, path: str, method: str, fields: dict):
    """Only split fields into path, query and body at the REST boundary."""
    validate_operation(spec, path, method)
    params = spec["paths"][path][method.lower()].get("parameters", [])
    body = fields.copy()
    path_params = {p["name"]: body.pop(p["name"]) for p in params if p["in"] == "path" and p["name"] in body}
    query = {p["name"]: body.pop(p["name"]) for p in params if p["in"] == "query" and p["name"] in body}
    if body and method == "GET":
        raise ValueError("Check the query parameters for this endpoint.")
    return api_path(path, path_params), query, body or None


def call_api(server: dict, name: str, arguments: dict, *, legacy: dict | None = None) -> dict:
    """Dispatch exactly one operation to the selected collection."""
    url = server["url"]
    try:
        if legacy is None:
            # Keep route selection and read/write checks on the server that
            # owns the API. Desktop installations can outlive many releases.
            reply = mcp_request(server, "tools/call", {"name": name, "arguments": arguments})
            content = reply.get("structuredContent")
            if not isinstance(content, dict) or not isinstance(content.get("records"), list) or len(content["records"]) != 1:
                raise ValueError("Invalid ArchiveBox MCP result.")
            result = content["records"][0]
            transport = "mcp"
        else:
            origin, _ = route(server["addresses"], server["collection_id"], server["url"])
            method = legacy.get("method", "GET")
            endpoint, query, body = operation(schema(origin), legacy["path"], method, legacy["fields"])
            check_legacy_access(origin, server["token"])
            result = request(origin, endpoint, method=method, token=server["token"], query=query, body=body)
            transport = "rest"
        success = not isinstance(result, dict) or result.get("success") is not False
        return {"server": url, "transport": transport, "success": success, "result": result}
    except requests.RequestException:
        return {"server": url, "success": False, "error": "Could not reach ArchiveBox."}
    except ValueError as error:
        # Invalid list paths are rejected by the selected collection's schema,
        # just as invalid parameters are rejected locally before dispatch.
        if name == "list":
            raise
        return {"server": url, "success": False, "error": str(error)}
