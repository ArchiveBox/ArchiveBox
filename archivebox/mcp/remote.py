"""ArchiveBox server connections shared by desktop MCP clients."""

import json
import os
import re
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

MCP_PATH = "/api/v1/mcp"
READ_ONLY = os.getenv("ARCHIVEBOX_MCP_READ_ONLY", "").lower() in {"true", "1"}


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


def request(origin: str, path: str, *, method="GET", token="", query=None, body=None) -> dict:
    # Never follow a redirect with credentials or allow session/.netrc credentials
    # from another tool to override the key selected for this archive.
    with requests.Session() as session:
        session.trust_env = False
        if path == MCP_PATH:
            session.headers["Accept"] = "application/json, text/event-stream"
        if token:
            session.headers["Authorization"] = f"Bearer {token}"
        with session.request(
            method,
            origin + path,
            params=query,
            json=body,
            allow_redirects=False,
            timeout=(5, 30),
            stream=True,
        ) as response:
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
    # Race only anonymous probes. Dispatch the actual operation exactly once,
    # since a lost response to a write does not imply that the write failed.
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        probes = {
            pool.submit(probe, url): url
            for url in addresses
            if (expected is None or expected or url == primary) and (not primary.startswith("https:") or url.startswith("https:"))
        }
        for future in as_completed(probes):
            identity = future.result()
            if identity is not None and (expected is None or identity == expected):
                return probes[future], identity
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


def connect(url: str, addresses: list[str], collection_id: str, token: str, read_only=False) -> None:
    origin = url
    if not isinstance(collection_id, str) or origin not in addresses or probe(origin) != collection_id:
        raise ValueError("Check the selected ArchiveBox server again.")
    if not token:
        raise ValueError("Enter an unrestricted superuser API key.")
    account = request(origin, "/api/v1/auth/check_api_token", method="POST", body={"token": token})
    if account.get("success") is not True:
        raise ValueError("Check the API key for this server.")
    check_access(origin, token)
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
                "read_only": bool(read_only),
            },
            saved,
        )
    os.replace(saved.name, destination)


def api_path(path: str, path_params) -> str:
    if path == MCP_PATH or not re.fullmatch(r"/api/v1/[\w/{}.-]+", path) or ".." in path or path.startswith("/api/v1/auth/"):
        raise ValueError("Choose a collection endpoint from help(command='/api/v1/').")
    params = path_params or {}
    if set(params) != set(re.findall(r"{(\w+)}", path)) or any(not re.fullmatch(r"[\w-]+", str(value)) for value in params.values()):
        raise ValueError("Supply path_params for the placeholders in the API path.")
    return re.sub(r"{(\w+)}", lambda match: str(params[match[1]]), path)


def validate_operation(spec: dict, path: str, method: str):
    if method not in {"GET", "PATCH", "POST", "DELETE", "PUT"} or method.lower() not in spec["paths"].get(path, {}):
        raise ValueError("This operation is unavailable. Check help for this server.")


def check_access(origin: str, token: str) -> str:
    # check_api_token also accepts limited snapshot keys. Check the actual
    # permission before creating or replacing a saved connection.
    if MCP_PATH in schema(origin)["paths"]:
        mcp_call(origin, token)
        return "MCP"
    check_legacy_access(origin, token)
    return "REST"


def check_legacy_access(origin: str, token: str):
    # Older servers have no MCP handshake. The folder rule schema contains
    # no records and requires the normal unrestricted superuser API auth.
    request(origin, "/api/v1/core/folders/rules", token=token)


def mcp_call(origin: str, token: str, name: str = "", arguments: dict | None = None) -> dict:
    """Use a new stateless session for each target so address changes are safe."""

    def send(method, params, number=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if number is not None:
            message["id"] = number
        reply = request(origin, MCP_PATH, method="POST", token=token, body=message)
        if number is None:
            return {}
        if not isinstance(reply, dict):
            raise ValueError("Invalid ArchiveBox MCP response.")
        if "error" in reply:
            raise ValueError(reply["error"]["message"])
        if reply.get("id") != number or "result" not in reply:
            raise ValueError("Invalid ArchiveBox MCP response.")
        return reply["result"]

    client = json.loads(Path(__file__).with_name("manifest.json").read_text())
    info = {"name": client["name"], "version": client["version"]}
    send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": info}, 1)
    send("notifications/initialized", {})
    if not name:
        return {}
    result = send("tools/call", {"name": name, "arguments": arguments}, 2)
    if "structuredContent" not in result:
        raise ValueError("Missing ArchiveBox MCP result.")
    return result["structuredContent"]


def call_api(accounts: list[dict], servers: list[str], path: str, method="GET", query=None, body=None, path_params=None) -> list[dict]:
    """Only dispatch explicit targets and methods published by each server."""
    if not servers or not isinstance(servers, list):
        raise ValueError("Select one or more saved server URLs.")
    selected = [server_at(accounts, url) for url in servers]
    # Resolve every URL before dispatch. Two addresses of the same collection
    # must never cause a write to run twice.
    if len({account["file"] for account in selected}) != len(selected):
        raise ValueError("Specify each server once.")
    if query is not None and (not isinstance(query, dict) or "api_key" in query):
        raise ValueError("Use a query object without credentials.")
    endpoint = api_path(path, path_params)

    def call(url: str, server: dict) -> dict[str, Any]:
        try:
            # Apply the preference separately on every target before dispatch.
            # CLI search uses a POST body to carry filters, but only reads snapshots.
            lookup = method == "GET" or (method == "POST" and path == "/api/v1/cli/search")
            if (READ_ONLY or server.get("read_only")) and not lookup:
                raise ValueError("Read-only access is enabled for this server.")
            origin, _ = route(server["addresses"], server["collection_id"], server["url"])
            spec = schema(origin)
            validate_operation(spec, path, method)
            # Decide before dispatch. Never replay a write over REST after
            # an error or lost response from an MCP-capable server.
            if MCP_PATH in spec["paths"]:
                args = {"path": path, "method": method, "query": query, "body": body, "path_params": path_params}
                content = mcp_call(origin, server["token"], "api", {k: v for k, v in args.items() if v is not None})
                if not isinstance(content, dict) or not isinstance(content.get("records"), list) or len(content["records"]) != 1:
                    raise ValueError("Invalid ArchiveBox MCP result.")
                result = content["records"][0]
                transport = "mcp"
            else:
                check_legacy_access(origin, server["token"])
                result = request(origin, endpoint, method=method, token=server["token"], query=query, body=body)
                transport = "rest"
            success = not isinstance(result, dict) or result.get("success") is not False
            return {"server": url, "transport": transport, "success": success, "result": result}
        except requests.RequestException:
            return {"server": url, "success": False, "error": "Could not reach ArchiveBox."}
        except ValueError as error:
            return {"server": url, "success": False, "error": str(error)}

    # A slow or offline archive must not block dispatch to the other servers.
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
        return list(pool.map(call, servers, selected))
