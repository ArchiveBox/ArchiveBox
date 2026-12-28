"""ArchiveBox server connections shared by desktop MCP clients."""

import json
import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests


def server_dir() -> Path:
    return Path.home() / ".config/archivebox/mcp/servers"


def servers() -> dict[str, dict]:
    return {path.stem: json.loads(path.read_text()) for path in sorted(server_dir().glob("*.json"))}


def request(origin: str, path: str, *, method="GET", token="", query=None, body=None) -> dict:
    # Never follow a redirect with credentials or allow session/.netrc credentials
    # from another tool to override the key selected for this archive.
    with requests.Session() as session:
        session.trust_env = False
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
            if response.status_code == 204:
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


def discover(addresses: list[str]) -> dict:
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
    origin, identity = route(origins)
    schema(origin)
    return {"url": origin, "addresses": origins, "collection_id": identity}


def connect(name: str, url: str, addresses: list[str], collection_id: str, username="", password="", token="") -> None:
    if not re.fullmatch(r"[\w][\w .-]{0,63}", name):
        raise ValueError("Use letters, numbers, spaces, periods or hyphens for the server name.")
    origin = url
    parsed = urlsplit(origin)
    if origin not in addresses or probe(origin) != collection_id:
        raise ValueError("Check the selected ArchiveBox server again.")
    if not token and parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Use HTTPS to sign in or enter an API key for this server.")
    if not token:
        login = request(origin, "/api/v1/auth/get_api_token", method="POST", body={"username": username, "password": password})
        token = login.get("token") if login.get("success") is True else None
        if not token:
            raise ValueError("Sign-in failed. Check your administrator username and password.")
    account = request(origin, "/api/v1/auth/check_api_token", method="POST", body={"token": token})
    if account.get("success") is not True:
        raise ValueError("Check the API key for this server.")
    # Per-server files avoid lost updates between apps. Atomic replacement keeps
    # readers from observing partial credentials. NamedTemporaryFile uses 0600.
    directory = server_dir()
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    destination = directory / f"{name}.json"
    for saved_name, server in servers().items():
        same = server["collection_id"] == collection_id if collection_id else server["url"] == origin
        if same and saved_name != name:
            raise ValueError(f"This collection is already saved as {saved_name}.")
        if not same and saved_name.casefold() == name.casefold():
            raise ValueError("Choose a different name for this server.")
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as saved:
        json.dump(
            {"addresses": addresses, "collection_id": collection_id, "url": origin, "username": account["username"], "token": token},
            saved,
        )
    os.replace(saved.name, destination)


def call_api(servers_by_name: dict, servers: list[str], path: str, method="GET", query=None, body=None, path_params=None) -> list[dict]:
    """Only dispatch explicit targets and methods published by each server."""
    if not servers or not isinstance(servers, list) or not all(isinstance(name, str) and name in servers_by_name for name in servers):
        raise ValueError("Select one or more saved names from servers.")
    if len(set(servers)) != len(servers):
        raise ValueError("Specify each server once.")
    if not re.fullmatch(r"/api/v1/[\w/{}.-]+", path) or ".." in path or path.startswith("/api/v1/auth/"):
        raise ValueError("Choose a collection endpoint from help(command='/api/v1/').")
    params = path_params or {}
    if set(params) != set(re.findall(r"{(\w+)}", path)) or any(not re.fullmatch(r"[\w-]+", str(value)) for value in params.values()):
        raise ValueError("Supply path_params for the placeholders in the API path.")
    endpoint = re.sub(r"{(\w+)}", lambda match: str(params[match[1]]), path)

    def call(name: str) -> dict[str, Any]:
        server = servers_by_name[name]
        try:
            origin, _ = route(server["addresses"], server["collection_id"], server["url"])
            operations = schema(origin)["paths"].get(path, {})
            if method.lower() not in operations or method not in {"GET", "PATCH", "POST", "DELETE", "PUT"}:
                raise ValueError("This operation is unavailable. Check help for this server.")
            result = request(origin, endpoint, method=method, token=server["token"], query=query, body=body)
            success = not isinstance(result, dict) or result.get("success") is not False
            return {"server": name, "success": success, "result": result}
        except requests.RequestException:
            return {"server": name, "success": False, "error": "Could not reach ArchiveBox."}
        except ValueError as error:
            return {"server": name, "success": False, "error": str(error)}

    # A slow or offline archive must not block dispatch to the other servers.
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
        return list(pool.map(call, servers))
