# /// script
# requires-python = ">=3.13"
# dependencies = ["pywebview==6.2.1", "requests==2.34.2"]
# ///
"""Sign in through the server's own admin page in a private desktop web view."""

import json
import sys
from importlib import import_module
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if __package__ or TYPE_CHECKING:
    from archivebox.mcp import remote
else:
    import remote


def sign_in(connection):
    # Only the desktop process has the script dependencies declared above.
    # Keep the web view out of the server's imports and runtime requirements.
    webview = import_module("webview")
    origin = connection["url"]
    url = urlsplit(origin)
    # Match the Apple client. Only this control origin or its exact admin
    # sibling can finish login, even when SSO navigates through other sites.
    hosts = {url.hostname}
    if url.hostname and ":" not in url.hostname and not url.hostname.replace(".", "").isdigit():
        prefix, _, base = url.hostname.partition(".")
        hosts.add("admin." + (base if prefix in {"api", "web", "admin"} else url.hostname))
    window = webview.create_window(f"ArchiveBox · {origin}", origin + "/admin/", width=780, height=760)
    connected = False

    def loaded():
        nonlocal connected
        page = window.get_current_url()
        if not page or connected:
            return
        current = urlsplit(page)
        if current.scheme != url.scheme or current.hostname not in hosts or current.port != url.port or current.username is not None:
            return
        if not current.path.startswith("/admin/") or current.path.startswith(("/admin/login", "/admin/logout")):
            return
        # The admin template issues or reuses this user's key for its own
        # widgets. Check the main page again across the asynchronous navigation.
        token = window.evaluate_js(f"location.href === {json.dumps(page)} && window.ARCHIVEBOX_API_KEY")
        if not isinstance(token, str) or not token or window.get_current_url() != page:
            return
        try:
            remote.connect(**connection, token=token)
            connected = True
        finally:
            window.destroy()

    window.events.loaded += loaded
    webview.start(private_mode=True)
    return connected


if __name__ == "__main__":
    sys.exit(0 if sign_in(json.load(sys.stdin)) else 1)
