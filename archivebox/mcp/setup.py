"""Short-lived local settings page for desktop clients."""

import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread, Timer

import requests

from .remote import connect, discover, server_dir, servers


def connections() -> list[dict]:
    # Only public account labels cross the MCP or browser boundary.
    return [{"name": name, "addresses": account["addresses"], "username": account["username"]} for name, account in servers().items()]


def setup_url() -> str:
    """Bind a fresh loopback origin so no public route or server login is needed to configure a client."""
    prefix = f"/{secrets.token_urlsafe(32)}/"
    assets = {
        "": ("text/html", "setup.html"),
        "setup.js": ("text/javascript", "setup.js"),
        "jsQR.min.js": ("text/javascript", "jsQR.min.js"),
        "icon.png": ("image/png", "plugin/assets/icon.png"),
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
                if "discover" in form:
                    return self.send_data(json.dumps(discover(form["discover"])).encode())
                if "remove" in form:
                    if form["remove"] not in servers():
                        return self.send_error(404)
                    (server_dir() / (form["remove"] + ".json")).unlink()
                else:
                    connect(**form)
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

    Thread(target=serve, daemon=True).start()
    expiry = Timer(900, server.shutdown)
    expiry.daemon = True
    expiry.start()
    return origin + prefix
