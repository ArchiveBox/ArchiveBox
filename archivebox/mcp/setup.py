"""Short-lived local settings page for desktop clients."""

import json
import os
import secrets
import subprocess
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread, Timer
from time import perf_counter
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests

if __package__ or TYPE_CHECKING:
    from . import remote
else:
    import remote


def connections() -> list[dict]:
    # Only public account labels cross the MCP or browser boundary.
    return [
        {
            "url": account["url"],
            "addresses": account["addresses"],
            "username": account["username"],
        }
        for account in remote.servers()
    ]


def check_server(server: str) -> dict:
    account = remote.server_at(remote.servers(), server)
    # Show the health request's round trip separately from checking permissions.
    start = perf_counter()
    url, _ = remote.route(account["addresses"], account["collection_id"], account["url"])
    latency_ms = round((perf_counter() - start) * 1000)
    transport = remote.check_access(url, account["token"])
    return {"url": url, "transport": transport, "latency_ms": latency_ms}


# Repeated server listings should share one listener until the link expires.
@cache
def setup_url() -> str:
    """Bind a fresh loopback origin so no public route or server login is needed to configure a client."""
    prefix = f"/{secrets.token_urlsafe(32)}/"
    # Only the launcher can opt into this setting. The CLI uses its working
    # directory and Claude Desktop uses its native picker.
    setting = os.environ.get("ARCHIVEBOX_DATA_DIR_FILE")
    data_dir_file = Path(setting) if setting else None
    assets = {
        "": ("text/html", "setup.html"),
        "setup.js": ("text/javascript", "setup.js"),
        "jsQR.min.js": ("text/javascript", "jsQR.min.js"),
        "icon.png": ("image/png", "assets/icon.png"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            # Keep the capability URL out of MCP logs.
            pass

        def send_data(self, data: bytes, kind="application/json", status=200):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != host or not self.path.startswith(prefix):
                return self.send_error(404)
            resource = self.path.removeprefix(prefix)
            if resource == "servers":
                return self.send_data(json.dumps(connections()).encode())
            if resource == "data_dir":
                if not data_dir_file:
                    return self.send_data(b"null")
                return self.send_data(json.dumps(data_dir_file.read_text() if data_dir_file.exists() else "").encode())
            if resource not in assets:
                return self.send_error(404)
            kind, file = assets[resource]
            self.send_data((Path(__file__).parent / file).read_bytes(), kind)

        def do_POST(self):
            # Require an exact browser origin in addition to the random path.
            if self.headers.get("Host") != host or self.headers.get("Origin") != origin or self.path != prefix + "servers":
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 16384 or self.headers.get_content_type() != "application/json":
                    return self.send_error(400)
                form = json.loads(self.rfile.read(size))
                if "data_dir" in form and data_dir_file:
                    value = form["data_dir"]
                    if not isinstance(value, str) or "\n" in value or "\r" in value:
                        raise ValueError("Enter one collection path.")
                    if value == "":
                        data_dir_file.unlink(missing_ok=True)
                    else:
                        directory = Path(value).expanduser() if value.startswith("~/") else Path(value)
                        if (
                            not directory.is_absolute()
                            or not (directory / "archive").is_dir()
                            or not any((directory / name).is_file() for name in ("ArchiveBox.conf", "index.sqlite3"))
                        ):
                            raise ValueError("Enter the full path to an initialized ArchiveBox collection.")
                        value = str(directory)
                        data_dir_file.write_text(value)
                    return self.send_data(json.dumps(value).encode())
                if "check" in form:
                    return self.send_data(json.dumps(check_server(form["check"])).encode())
                if "discover" in form:
                    return self.send_data(json.dumps(remote.discover(form["discover"])).encode())
                login = form.pop("login", False)
                if "edit" in form:
                    # Keep keys on disk. A blank field means reuse the key only
                    # after checking the edited addresses against this collection.
                    saved = remote.server_at(remote.servers(), form["edit"])
                    connection = remote.discover(form.get("addresses", saved["addresses"]), saved)
                    if not login:
                        connection["token"] = form.get("token") or saved["token"]
                    form = connection
                if login:
                    url = urlsplit(form["url"])
                    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}):
                        raise ValueError("Sign in over HTTPS or localhost.")
                    # WebKit needs a main thread. Isolate each login so accounts
                    # never share cookies and credentials never cross MCP stdio.
                    result = subprocess.run(
                        [os.getenv("UV", "uv"), "run", "--script", str(Path(__file__).with_name("login.py"))],
                        input=json.dumps(form).encode(),
                        stdout=subprocess.DEVNULL,
                    )
                    if result.returncode:
                        raise ValueError("Sign-in was not completed. Sign in as a superuser or paste an API key.")
                elif "remove" in form:
                    remote.server_at(remote.servers(), form["remove"])["file"].unlink()
                else:
                    remote.connect(**form)
                self.send_data(json.dumps(connections()).encode())
            except requests.RequestException:
                self.send_data(b'{"error":"Could not reach the ArchiveBox API."}', status=400)
            except (ValueError, TypeError, KeyError, OSError) as error:
                self.send_data(json.dumps({"error": str(error)}).encode(), status=400)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host = f"127.0.0.1:{server.server_port}"
    origin = "http://" + host

    def serve():
        with server:
            server.serve_forever()

    def expire():
        setup_url.cache_clear()
        server.shutdown()

    Thread(target=serve, daemon=True).start()
    expiry = Timer(900, expire)
    expiry.daemon = True
    expiry.start()
    return origin + prefix
