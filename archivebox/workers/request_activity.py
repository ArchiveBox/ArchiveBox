from functools import partial
from django_model_workers.request_activity import RequestActivity
from archivebox.core.replay_timing import REPLAY_PREHEADER_TIMEOUT_AT

_FAMILIES = ("other", "api", "progress", "admin", "search", "opencode", "export", "static", "snapshot_replay", "original_replay")
_REPLAY_FAMILIES = {"snapshot_replay", "original_replay"}
_KEY = "archivebox.request_activity"
REPLAY_PREHEADER_DEADLINE = "archivebox.arm_replay_preheader_deadline"


def _replay_shape(attrs, family):
    view = attrs.get("resolver_match")
    name = view.view_name if view is not None else ""
    query = attrs.get("GET")
    if name in {"snapshot-path-url", "snapshot-path-url-nodate"}:
        return "url_lookup"
    if view is not None and name in {"snapshot-path", "snapshot-path-nodate"}:
        if not view.kwargs.get("snapshot_id"):
            return "domain_lookup"
        if query is None:
            return "unresolved"
        if query.get("files"):
            return "file_list"
        return "detail" if (view.kwargs.get("path") or "") in {"", "index.html"} else "output_path"
    if name == "web-add":
        return "web_add"
    if name == "snapshot-replay" or (view is None and family == "snapshot_replay" and attrs.get("archivebox_snapshot") is not None):
        # Snapshot hosts dispatch directly in middleware, outside Django's
        # resolver. Copy only fixed labels from the route and already-read mode.
        if query is None:
            return "unresolved"
        if query.get("files"):
            return "file_list"
        if query.get("raw"):
            return "raw_output"
        if query.get("preview") == "thumbnail":
            return "thumbnail"
        if query.get("preview"):
            return "preview"
        path = (view.kwargs.get("path") if view is not None else attrs.get("path_info", "")) or ""
        if path in {"", "/", "index.html", "/index.html"}:
            return "detail"
        return "html_output" if path[-5:].lower().endswith((".html", ".htm")) else "output"
    if family in {"snapshot_replay", "original_replay"}:
        return "unresolved" if family == "snapshot_replay" else "original"
    return None


def mark_request_family(request, family):
    scope = getattr(request, "scope", {})
    request_stats.mark(scope, family)
    # The path alone is not enough: a replay host can also serve a login
    # page, redirect or API. Only the actual replay handler arms the timeout.
    if family == "snapshot_replay" and (arm := scope.get(REPLAY_PREHEADER_DEADLINE)) is not None:
        arm()


def _family(scope):
    path = scope.get("path", "")
    if path == "/progress.json":
        return "progress"
    if path.startswith("/admin/agent/"):
        return "opencode"
    if "/search-stream/" in path:
        return "search"
    if path.startswith("/admin/"):
        return "admin"
    if path.startswith("/api/"):
        return "api"
    if path.startswith("/static/"):
        return "static"
    if path.startswith("/web/"):
        return "snapshot_replay"
    return "other"


request_stats = RequestActivity(
    families=_FAMILIES,
    classify=_family,
    key=_KEY,
    timeout_key=REPLAY_PREHEADER_TIMEOUT_AT,
    exclude=("static", "progress"),
    fixed=("original_replay",),
)
pending_replays = partial(request_stats.pending, classify=_replay_shape)
replay_disconnect_cleanup = partial(request_stats.disconnect_cleanup, families=_REPLAY_FAMILIES)
