"""Bounded aggregate ASGI activity, not attribution of process allocations."""

import re
import threading
from time import monotonic
from weakref import ref

from archivebox.core.replay_timing import REPLAY_PREHEADER_TIMEOUT_AT

_FAMILIES = ("other", "api", "progress", "admin", "search", "opencode", "export", "static", "snapshot_replay", "original_replay")
_REPLAY_FAMILIES = {"snapshot_replay", "original_replay"}
_STAGES = ("pending", "response_started", "body_started", "finishing")
_REQUEST_SAMPLE_LIMIT = 64
_REQUESTS = {}
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
_VIEW_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,120}")
_KEY = "archivebox.request_activity"
REPLAY_PREHEADER_DEADLINE = "archivebox.arm_replay_preheader_deadline"
_LOCK = threading.Lock()
# Count connected and disconnect-observed lifetimes separately without
# changing the existing response-stage counters exposed to callers.
_COUNTS = {(family, stage): [0, 0] for family in _FAMILIES for stage in _STAGES}


def request_activity():
    with _LOCK:
        return {f"{family}.{stage}": sum(counts) for (family, stage), counts in _COUNTS.items()}


def replay_disconnect_cleanup(now):
    """Report exact counts, with age from the existing bounded sample."""
    with _LOCK:
        count = sum(counts[1] for (family, _), counts in _COUNTS.items() if family in _REPLAY_FAMILIES)
        oldest = (
            min(
                (entry.disconnected_at for entry in _REQUESTS if entry.family in _REPLAY_FAMILIES and entry.disconnected_at is not None),
                default=None,
            )
            if count
            else None
        )
    return {"count": count, "oldest_sample_ms": round(max(0, now - oldest) * 1000, 1) if oldest is not None else None}


def bind_request_activity(request):
    """Track a weak reference only; don't keep Django requests alive."""
    activity = request.scope.get(_KEY)
    if not isinstance(activity, _Activity):
        return
    with _LOCK:
        if not activity.active or activity.family in {"static", "progress"}:
            return
        if len(_REQUESTS) >= _REQUEST_SAMPLE_LIMIT:
            # Keep older pre-header requests when a burst arrives. A younger
            # request may replace one that has already started its response.
            replace = next((entry for entry in reversed(_REQUESTS) if entry.stage != "pending"), None)
            if replace is None:
                return
            del _REQUESTS[replace]
        _REQUESTS[activity] = ref(request)


def _known_actor(attributes):
    for key in ("_cached_user", "_acached_user", "user"):
        user = attributes.get(key)
        if user is None:
            continue
        # Reading through SimpleLazyObject would trigger session auth. Inspect
        # only concrete in-memory values; no lazy attributes, sessions or tokens.
        try:
            value = object.__getattribute__(user, "__dict__").get("id")
        except AttributeError:
            continue
        if type(value) is int and 0 < value < 2**63:
            return value
    return None


def sampled_requests():
    """Return bounded scalar route information for existing RSS warnings only."""
    with _LOCK:
        entries = [(weak_request, activity.family, activity.stage) for activity, weak_request in _REQUESTS.items()]
    result = []
    for weak_request, family, stage in entries:
        request = weak_request()
        if request is None:
            continue
        attrs = vars(request)
        view = attrs.get("resolver_match")
        name = view.view_name if view is not None else ""
        method = attrs.get("method")
        result.append(
            {
                "route": name if isinstance(name, str) and _VIEW_NAME.fullmatch(name) else family,
                "method": method if method in _METHODS else "other",
                "stage": stage,
                "actor": _known_actor(attrs),
            },
        )
    return result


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


def slow_pending_requests(now):
    """Count connected requests still waiting a second for their first headers."""
    with _LOCK:
        return sum(entry.stage == "pending" and entry.disconnected_at is None and now - entry.started_at >= 1.0 for entry in _REQUESTS)


def pending_replays(now):
    """Use the existing weak sample, never resolving a view or parsing its query."""
    with _LOCK:
        entries = [
            (weak_request, activity.family, activity.started_at)
            for activity, weak_request in _REQUESTS.items()
            if activity.stage == "pending"
        ]
    rows = []
    for weak_request, family, started_at in entries:
        request = weak_request()
        if request is not None and (shape := _replay_shape(vars(request), family)) is not None:
            rows.append({"shape": shape, "elapsed_ms": round(max(0.0, now - started_at) * 1000, 1)})
    return rows


class _Activity:
    """Only fixed labels; never retain a scope, request, task or body."""

    def __init__(self, family):
        self.family = family
        self.stage = "pending"
        self.started_at = monotonic()
        self.disconnected_at = None
        self.active = True
        with _LOCK:
            _COUNTS[self.family, self.stage][0] += 1

    def change(self, *, family=None, stage=None, disconnect=False):
        with _LOCK:
            if not self.active:
                return
            _COUNTS[self.family, self.stage][self.disconnected_at is not None] -= 1
            # ASGI can also report http.disconnect after a finished response.
            # Only remember events observed before the final send has returned;
            # later body/finish messages must not erase that observation.
            if disconnect and self.disconnected_at is None and self.stage != "finishing":
                self.disconnected_at = monotonic()
            if family in _FAMILIES and self.family != "original_replay":
                self.family = family
            if stage in _STAGES:
                self.stage = stage
            _COUNTS[self.family, self.stage][self.disconnected_at is not None] += 1

    def close(self):
        with _LOCK:
            if self.active:
                _COUNTS[self.family, self.stage][self.disconnected_at is not None] -= 1
                self.active = False
                _REQUESTS.pop(self, None)


def mark_request_family(request, family):
    scope = getattr(request, "scope", {})
    activity = scope.get(_KEY)
    if isinstance(activity, _Activity):
        activity.change(family=family)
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


class RequestActivityObserver:
    """Observe until application cleanup finishes, including suspended streams.

    No per-request logs, body inspection or extra receive calls. The memory
    observer reads counters and a capped weak sample only when reporting growth.
    Stages describe ASGI messages, not proof that bytes reached a client.
    """

    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.application(scope, receive, send)
        activity = _Activity(_family(scope))
        timeout_at = scope.get(REPLAY_PREHEADER_TIMEOUT_AT)
        scope = {**scope, _KEY: activity}

        async def observed_receive():
            message = await receive()
            # Admission can finish a 504 outside observed_send. An ASGI
            # disconnect after that timeout is not evidence of client abort.
            if message["type"] == "http.disconnect" and (timeout_at is None or timeout_at() is None):
                activity.change(disconnect=True)
            return message

        async def observed_send(message):
            kind = message["type"]
            if kind in {"http.response.start", "websocket.accept"}:
                activity.change(stage="response_started")
            elif kind in {"http.response.body", "websocket.send"}:
                if activity.stage != "body_started":
                    activity.change(stage="body_started")
            await send(message)
            if kind == "websocket.close" or (kind == "http.response.body" and not message.get("more_body", False)):
                activity.change(stage="finishing")

        try:
            return await self.application(scope, observed_receive if scope["type"] == "http" else receive, observed_send)
        finally:
            activity.close()
