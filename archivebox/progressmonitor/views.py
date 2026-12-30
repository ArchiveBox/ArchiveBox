__package__ = "archivebox.progressmonitor"

from collections import Counter
import os
import re
import socket
import time
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from itertools import chain
from pathlib import Path
from threading import Lock
from typing import Literal
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache, caches
from django.db import DatabaseError
from django.db.models import Case, CharField, Count, Exists, Max, OuterRef, Q, Value, When
from django.db.models.functions import Cast, Substr
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone

from archivebox.core.permissions import can_view_snapshot, can_view_snapshots, scoped_records
from archivebox.core.routes_util import (
    build_snapshot_detail_url,
    build_snapshot_url,
    domain_favicon_url,
    get_admin_host,
    get_api_base_url,
    host_matches,
)
from archivebox.misc.logging_util import printable_filesize
from archivebox.plugins.discovery import (
    discover_plugin_configs,
    get_enabled_plugins,
    get_plugin_catalog,
    get_plugin_default_output_path,
    get_plugin_icon,
    get_plugin_name,
    get_search_backends,
    get_snapshot_role_names,
    get_snapshot_role_outputs,
    get_snapshot_role_result,
)
from archivebox.plugins.selection import parse_plugin_selection
from archivebox.progressmonitor.collection import NAVIGATION_ERROR, rate_limit_until, snapshot_retry_history
from archivebox.workers.models import RETRY_AT_MAX


_SEED_PREVIEW_LENGTH = 4096


def _crawl_domains(seed: str) -> str:
    from archivebox.crawls.models import Crawl

    # A partial final line could end in the middle of a hostname or credentials.
    if len(seed) > _SEED_PREVIEW_LENGTH:
        seed = seed[:_SEED_PREVIEW_LENGTH].rpartition("\n")[0]
    domains = []
    for _, url in Crawl.iter_url_lines(seed):
        try:
            host = (urlsplit(url).hostname or "").removeprefix("www.")
        except ValueError:
            continue
        if not host or host in domains:
            continue
        if len(domains) == 2:
            domains.append("…")
            break
        domains.append(host)
    return ", ".join(domains)


def _crawl_source(crawl: dict) -> str:
    if crawl["schedule_id"]:
        return "Scheduled Crawl"
    # A server command recorded by older HTTP submissions doesn't identify
    # the caller. Only show known origins, never raw command arguments.
    label = crawl["label"]
    if match := re.fullmatch(r"archivebox add \(from (Web UI Add Page|Browser Extension|API)\)", label):
        return match[1]
    if re.match(r"^(?:\S+@\S+ \$ )?archivebox add\b", label):
        return "CLI"
    return ""


@lru_cache(maxsize=64)
def _snapshot_hook_count(selection: tuple[str, ...]) -> int:
    # A peer's thumbnail cache is local to its worker. Use the same frozen
    # hook plan there, so each new result doesn't move the finish line.
    return len(get_plugin_catalog().hooks("Snapshot", names=list(selection)))


def progress_endpoint(scope: Literal["crawl", "snapshot"] | None = None, object_id: object | None = None) -> str:
    """Return the canonical same-origin progress endpoint for monitor embeds."""
    if not scope or object_id is None:
        return "/progress.json"
    return f"/progress.json?{scope}_id={str(object_id).replace('-', '')}"


@lru_cache(maxsize=1)
def _live_progress_plugin_names() -> tuple[frozenset[str], frozenset[str]]:
    plugin_configs = discover_plugin_configs()
    indexing_plugin_names = frozenset(plugin.name for plugin in get_search_backends().values())
    download_plugin_names = frozenset(
        plugin_name
        for plugin_name, plugin_config in plugin_configs.items()
        if plugin_config.get("output_mimetypes") and plugin_name not in indexing_plugin_names
    )
    return download_plugin_names, indexing_plugin_names


# Hundreds of hook paths are labeled on every one-second poll: plain string
# splits, because building pathlib objects for each one cost ~45ms per request.
def _hook_details(hook_name: str, plugin: str = "setup") -> tuple[str, str, str, str]:
    normalized_hook_name = hook_name.rstrip("/").rpartition("/")[2] if hook_name else ""
    if not normalized_hook_name:
        return (plugin, plugin, "unknown", "")

    phase = "unknown"
    if normalized_hook_name == "InstallEvent":
        phase = "install"
    elif normalized_hook_name.startswith("on_CrawlSetup__"):
        phase = "crawl"
    elif normalized_hook_name.startswith("on_Snapshot__"):
        phase = "snapshot"

    label = normalized_hook_name
    if "__" in normalized_hook_name:
        label = normalized_hook_name.split("__", 1)[1]
    label = label.rsplit(".", 1)[0]
    # .finite/.daemon/.bg say how a hook runs, not what it is; keep them out of badges.
    label = ".".join(part for part in label.split(".") if part not in ("finite", "daemon", "bg"))
    if len(label) > 3 and label[:2].isdigit() and label[2] == "_":
        label = label[3:]
    label = label.replace("_", " ").strip() or plugin

    return (plugin, label, phase, normalized_hook_name)


def _process_label(cmd: list | None) -> tuple[str, str, str, str]:
    if not isinstance(cmd, list):
        return ("", "setup", "unknown", "")
    hook_path = next(
        (arg for arg in cmd if isinstance(arg, str) and (name := arg.rpartition("/")[2]).startswith("on_") and "__" in name),
        "",
    )
    if not hook_path and cmd and isinstance(cmd[0], str):
        hook_path = cmd[0]

    if not hook_path:
        return ("", "setup", "unknown", "")

    parent, _, name = hook_path.rstrip("/").rpartition("/")
    return _hook_details(name, plugin=parent.rpartition("/")[2] or "setup")


# Django's progress caches are process-local. Concurrent tabs must share a
# cold sample too: get_or_set evaluates the expensive callback in every thread.
# Fixed lock stripes bound memory even when many different snapshots are open.
_poll_locks = tuple(Lock() for _ in range(64))
# Trees can acquire a header lock while building. Separate the lock pools so
# two simultaneous views of different snapshots cannot deadlock on a collision.
_header_locks = tuple(Lock() for _ in range(64))
_runner_lock = Lock()


def _runner():
    from archivebox.crawls.base_algorithm import live_runner_machines
    from archivebox.machine.models import Machine, Process

    machine = Machine.current_readonly()
    machine_id = machine.id if machine is not None else None
    orchestrator_proc = (
        Process.objects.filter(
            machine_id=machine_id,
            process_type=Process.TypeChoices.ORCHESTRATOR,
            status=Process.StatusChoices.RUNNING,
        )
        .only("pid", "started_at", "machine_id", "env", "cmd", "status")
        .order_by("-started_at")
        .first()
        if machine_id is not None
        else None
    )
    # A stopped runner cannot reconcile its own stale row. Validate only
    # this one candidate using the existing PID/start-time/namespace guard;
    # leave historical process rows and remote namespace semantics intact.
    pid = orchestrator_proc.pid if orchestrator_proc and orchestrator_proc.is_running else None
    # A peer can drain the same queue, but its PID belongs to another namespace.
    running = pid is not None or live_runner_machines().exclude(pk=machine_id).exists()
    return machine_id, pid, running


def _sampled_runner():
    # One PID/namespace check per worker per 15s, even for ten different
    # authorized scopes. The runner identity is machine-wide.
    with _runner_lock:
        return cache.get_or_set("progress-runners", _runner, timeout=15) or _runner()


def _list_progress(request, *, public=False):
    from archivebox.core.admin_site import archivebox_admin
    from archivebox.core.admin_snapshots import SnapshotAdmin
    from archivebox.core.list_results_util import _archive_result_from_row, load_snapshot_list_results
    from archivebox.core.models import Snapshot
    from archivebox.core.permissions import discoverable_snapshots_queryset
    from archivebox.core.templatetags.core_tags import plugin_card
    from archivebox.core.views import PublicIndexView

    # Use the same bounded projection and escaped links as the initial page.
    # Never read archived files or fetch full output manifests here.
    keys = {key: count for key, _, count in (item.partition(":") for item in request.GET["rows"].split(",")[:20])}
    rows = Snapshot.objects.filter(pk__in=[k for k in keys if len(k) == 32 and all(c in "0123456789abcdef" for c in k)])
    if public:
        rows = discoverable_snapshots_queryset(request, rows)
    else:
        rows = scoped_records(request.user, rows)
    rows = rows.select_related("crawl__created_by").only(*PublicIndexView()._base_public_snapshot_fields(), "retry_at")
    summaries = load_snapshot_list_results(rows, images_only=True)
    primary = get_snapshot_role_names("primary_preview")
    cards = [name for name in get_snapshot_role_names("thumbnail") if name not in primary]
    admin = SnapshotAdmin(Snapshot, archivebox_admin)
    admin.request = request
    result = {}
    for row in rows:
        until = row.status == "queued" and not public and rate_limit_until(request, row.crawl_id, row.pk, row.retry_at)
        if row.status == "queued" and not until and not any(row.live_preview):
            continue
        summary = summaries[row.pk]
        row._admin_output_results = summary.results
        row._admin_progress_stats = row.get_progress_stats(counts=summary.status_counts + summary.unnamed_status_counts)
        _, title, path = row.live_preview
        # The bar counts hooks. The file pile counts saved results and can
        # change when an already-completed hook publishes another output.
        old_count, _, old_image = keys[str(row.pk)].partition(":")
        saved_results = [item for item in summary.results if item.status == "succeeded"]
        count = str(len(saved_results))
        kind = "image"
        revision = ""
        if summary.thumbnail_image_paths:
            name, saved = summary.thumbnail_image_paths[0]
            if name in primary:
                kind, path = "primary_preview", saved
            elif not path:
                path = saved
            if path == saved:
                # A new screenshot can reuse the previous filename. Only
                # this plugin's results should invalidate the cached cover.
                revision = max(item.id for item in saved_results if item.plugin == name)
        elif not path:
            # Request a single existing card in its isolated snapshot origin.
            # Text-only cards shouldn't displace a real page image.
            available = summary.first_succeeded_by_plugin(with_output=True)
            card = next((available[name] for name in cards if name in available), None)
            if card and card.plugin in get_snapshot_role_names("list_icon"):
                path = card.embed_path() or path
                revision = card.id
            elif card:
                kind = "card"
                context = {"request": request, "card_is_thumbnail": True, "card_modified_at": row.created_at}
                path = plugin_card(context, _archive_result_from_row(card))
        image = sha256((revision + path).encode()).hexdigest()[:12] if path else ""
        if image == old_image:
            path = ""
        elif path and kind in {"image", "primary_preview"} and not path.startswith("data:image/jpeg;"):
            path = build_snapshot_url(str(row.pk), path, request=request, config=request.archivebox_config)
            if revision:
                path += f"?_abx_rev={revision}"
        files = admin.files(row) if count != old_count else None
        # A preview can arrive before the first hook starts. Do not assign
        # a completion percentage until the runner knows the actual hook count.
        bar = '<progress title="Queued"></progress>' if row.status == "queued" and not until else admin.status_with_progress(row)
        result[str(row.pk)] = [row.status, bar, row.title or title, path, files, f"{count}:{image}", kind]
    return result


def _add_telemetry(payload, request, *, background=False):
    if not payload["is_admin"]:
        return
    # A load balancer can switch web servers between minute-long node samples.
    if request.user.is_superuser:
        from archivebox.workers.archive_jobs import archive_job_progress

        # Only the visible admin monitor drives queue sampling. A background
        # heartbeat must never start a count, and collection/metrics clients
        # have no job bars to refresh. Both compact and expanded monitors
        # send poll, including the immediate poll=0 after an admin action.
        if not background and "poll" in request.GET and not getattr(request, "migration_warning", None):
            payload["archive_jobs"] = cache.get_or_set("archive-job-progress", lambda: archive_job_progress(live=True), timeout=1)
        payload["server_hostname"] = os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip() or socket.gethostname()
    if not background and request.GET.get("rows"):
        payload["rows"] = _list_progress(request)
    if request.GET.get("metrics") == "1" or request.GET.get("collection") == "1":
        from archivebox.progressmonitor.collection import collection_summary

        payload["collection"] = collection_summary(request.user, refresh=not background)
    if request.GET.get("metrics") == "1":
        from archivebox.progressmonitor.metrics import progress_metrics

        payload["metrics"] = progress_metrics(request.user, system_only=background)


def _poll_summary(request, scope, snapshot, is_admin, header_key, background):
    from archivebox.core.models import Snapshot
    from archivebox.machine.models import Process

    # An offscreen tab can read the latest header, but must never cause a count,
    # hook/process inventory, or output lookup just to keep that header warm.
    _, pid, running = _sampled_runner()
    header = cache.get(header_key)
    if header is None and not background:
        with _header_locks[hash(header_key) % len(_header_locks)]:
            header = cache.get(header_key)
            if header is None:
                snapshots = Snapshot.objects.all()
                if not is_admin:
                    snapshots = snapshots.filter(pk=snapshot.pk)
                elif not request.user.is_superuser:
                    snapshots = scoped_records(request.user, snapshots)
                queued = snapshots.filter(status=Snapshot.StatusChoices.QUEUED).count()
                # Multiple hooks can share a snapshot and STARTED can outlive
                # a worker. Match the same directory IDs as the expanded tree
                # across all nodes, reading only live paths and authorized IDs.
                paths = (
                    Process.objects.filter(
                        status=Process.StatusChoices.RUNNING,
                        process_type__in=(Process.TypeChoices.HOOK, Process.TypeChoices.BINARY),
                    )
                    .order_by()
                    .values_list("pwd", flat=True)
                )
                ids = {
                    part.replace("-", "")
                    for path in paths
                    if path
                    for part in Path(path).parts
                    if re.fullmatch("[0-9a-f]{32}", part.replace("-", ""))
                }
                header = {
                    "snapshots_queued": queued,
                    "snapshots_active": snapshots.filter(pk__in=ids, status=Snapshot.StatusChoices.STARTED).count(),
                }
                cache.set(header_key, header, timeout=15)
    payload = {"is_admin": is_admin, "scope": scope, "server_time": timezone.now().isoformat(), **(header or {})}
    payload.update(orchestrator_running=running, orchestrator_pid=pid)
    _add_telemetry(payload, request, background=background)
    return JsonResponse(payload)


def _result_status_counts(rows) -> dict[str, int]:
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    download_plugins, indexing_plugins = _live_progress_plugin_names()
    results = Counter()
    downloads = Counter()
    indexing = Counter()
    for row in rows:
        status = row["status"]
        results[status] += row["count"]
        # Leftover open results of a finished or cancelled capture are not downloads.
        if (
            row["plugin"] in download_plugins
            and row["snapshot__status"] in Snapshot.RUNNABLE_STATES
            and row["snapshot__crawl__status"] in Crawl.RUNNABLE_STATES
        ):
            downloads[status] += row["count"]
        if row["plugin"] in indexing_plugins:
            indexing[status] += row["count"]

    active, queued = ArchiveResult.StatusChoices.STARTED, ArchiveResult.StatusChoices.QUEUED
    return {
        "archiveresults_active": results[active],
        "archiveresults_queued": results[queued],
        "downloads_active": downloads[active],
        "downloads_queued": downloads[queued],
        "indexing_active": indexing[active],
        "indexing_queued": indexing[queued],
    }


def live_progress_view(request, *, authorized_snapshot=None):
    """Read-only live progress; keep the server-side request below 100 ms.

    Every caller, including snapshot replay, must use bounded DB reads and
    cached metadata only. Never walk, stat, open, or reconcile archive/persona
    files here, probe Supervisor, or perform network/subprocess work. Captures
    publish their state to the DB; file existence and freshness belong to the
    separate output/image request. Do not scan history or rebuild inventories
    in this one-second polling path; expensive totals belong off the request.
    """
    started = time.perf_counter()
    detail_lock = None
    detail_key = header_key = None
    try:
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Process

        snapshot_id_filter = (request.GET.get("snapshot_id") or "").strip().replace("-", "")
        crawl_id_filter = (request.GET.get("crawl_id") or "").strip().replace("-", "")
        is_admin = can_view_snapshots(request)
        can_view_crawls = is_admin and (request.user.has_perm("crawls.view_crawl") or request.user.has_perm("crawls.change_crawl"))
        screenshots_only = request.GET.get("screenshots") == "1"
        focus_snapshot = request.GET.get("focus_snapshot", "")
        if not re.fullmatch("[0-9a-f]{32}", focus_snapshot):
            focus_snapshot = ""

        if request.GET.get("rows") and not request.GET.get("poll") and request.archivebox_config.PUBLIC_INDEX:
            return JsonResponse(_list_progress(request, public=True))
        scoped_snapshot = None
        if snapshot_id_filter:
            import uuid as _uuid

            try:
                _uuid.UUID(snapshot_id_filter)
            except (TypeError, ValueError):
                return JsonResponse({"error": "Invalid snapshot_id"}, status=400)
            scoped_snapshot = (
                Snapshot.objects.filter(id=snapshot_id_filter).only("id", "permissions", "status", "crawl_id", "folder_id", "url").first()
            )
            authorized_snapshot_id = str(getattr(authorized_snapshot, "id", "")).replace("-", "")
            if scoped_snapshot is None or (
                authorized_snapshot_id != str(scoped_snapshot.id).replace("-", "") and not can_view_snapshot(request, scoped_snapshot)
            ):
                return JsonResponse({"error": "Permission denied"}, status=403)
            # A shared Snapshot grants its progress, not the parent Crawl's
            # seeds, tags or persona. Use the single-page projection in that case.
            if is_admin and not request.user.is_superuser:
                is_admin = can_view_crawls and scoped_records(request.user, Crawl.objects.filter(pk=scoped_snapshot.crawl_id)).exists()
        elif not is_admin or (crawl_id_filter and not can_view_crawls):
            return JsonResponse({"error": "Permission denied"}, status=403)

        scope = {
            "snapshot_id": str(scoped_snapshot.pk) if scoped_snapshot is not None else "",
            "snapshot_status": scoped_snapshot.status if scoped_snapshot is not None else "",
            "crawl_id": crawl_id_filter,
        }
        # The monitor accepts a short-lived sample. Authorization (including
        # snapshot visibility) is always checked before reusing any response.
        if request.GET.get("poll") == "1":
            audience = (
                ("all" if request.user.is_superuser else f"owner-{request.user.pk}") if is_admin else f"snapshot-{scope['snapshot_id']}"
            )
            header_key = f"progress-header:{audience}"
            if request.GET.get("tree") == "0" or request.GET.get("background") == "1":
                response = _poll_summary(request, scope, scoped_snapshot, is_admin, header_key, request.GET.get("background") == "1")
                response["Server-Timing"] = f"progress;dur={(time.perf_counter() - started) * 1000:.1f}"
                return response
        # Delegated grants can change between polls. Cache counts but
        # re-evaluate access before returning any delegated rows.
        if header_key and (not is_admin or request.user.is_superuser):
            # Rendered URLs depend on the origin. Different owners, expanded
            # buckets, and scoped snapshot states must never share a tree.
            key_parts = (
                header_key,
                request.scheme,
                request.get_host(),
                *scope.values(),
                request.GET.get("rows", ""),
                request.GET.get("more_snapshots", ""),
                screenshots_only,
                focus_snapshot,
                request.GET.get("expanded_crawl"),
                request.GET.get("metrics"),
                request.GET.get("collection"),
            )
            detail_key = "progress-tree:" + sha256(repr(key_parts).encode()).hexdigest()
            detail_lock = _poll_locks[hash(detail_key) % len(_poll_locks)]
            detail_lock.acquire()
            cached = cache.get(detail_key)
            if cached is not None:
                response = HttpResponse(cached, content_type="application/json")
                response["Server-Timing"] = f"progress;dur={(time.perf_counter() - started) * 1000:.1f}"
                return response

        request_config = request.archivebox_config
        now = timezone.now()
        crawl_scope = Crawl.objects.all()
        snapshot_scope = Snapshot.objects.all()
        archiveresult_scope = ArchiveResult.objects.all()
        if is_admin and not request.user.is_superuser:
            crawl_scope = scoped_records(request.user, crawl_scope) if can_view_crawls else crawl_scope.none()
            snapshot_scope = scoped_records(request.user, snapshot_scope)
            archiveresult_scope = archiveresult_scope.filter(snapshot_id__in=snapshot_scope.order_by().values("pk"))
        # Header badges (queued, active, workers, throughput) always describe the
        # admin's whole collection; only the tree below follows the page's scope.
        # Guests on a public snapshot page only ever see that snapshot.
        header_crawl_scope, header_snapshot_scope, header_archiveresult_scope = crawl_scope, snapshot_scope, archiveresult_scope
        if scoped_snapshot is not None:
            snapshot_scope = Snapshot.objects.filter(id=scoped_snapshot.id)
            crawl_scope = Crawl.objects.filter(id=scoped_snapshot.crawl_id)
            archiveresult_scope = ArchiveResult.objects.filter(snapshot_id=scoped_snapshot.id)
        elif crawl_id_filter:
            snapshot_scope = snapshot_scope.filter(crawl_id=crawl_id_filter)
            crawl_scope = crawl_scope.filter(id=crawl_id_filter)
            archiveresult_scope = archiveresult_scope.filter(snapshot__crawl_id=crawl_id_filter)
        if not is_admin:
            header_crawl_scope, header_snapshot_scope, header_archiveresult_scope = crawl_scope, snapshot_scope, archiveresult_scope

        def is_current_run_timestamp(event_ts, run_started_at) -> bool:
            if run_started_at is None:
                return True
            if event_ts is None:
                return False
            return event_ts >= run_started_at

        def archiveresult_matches_current_run(ar, run_started_at) -> bool:
            if run_started_at is None:
                return True
            if ar.status in (
                ArchiveResult.StatusChoices.QUEUED,
                ArchiveResult.StatusChoices.STARTED,
                ArchiveResult.StatusChoices.BACKOFF,
            ):
                return True
            event_ts = ar.end_ts or ar.start_ts or ar.modified_at or ar.created_at
            return is_current_run_timestamp(event_ts, run_started_at)

        def snapshot_output_url(snapshot, output_path: str) -> str:
            return build_snapshot_url(str(snapshot["id"]), output_path, request=request, config=request_config)

        def snapshot_archive_path(snapshot) -> str:
            crawl = crawls_by_id.get(str(snapshot["crawl_id"]))
            return Snapshot.archive_path_for_values(
                fs_version=snapshot["fs_version"],
                timestamp=snapshot["timestamp"],
                snapshot_id=snapshot["id"],
                url=snapshot["url"],
                username=crawl["created_by__username"] if crawl is not None and crawl["created_by_id"] else "web",
                bookmarked_at=snapshot["bookmarked_at"],
                created_at=snapshot["created_at"],
            )

        def snapshot_view_url(snapshot, output_path: str = "") -> str:
            return build_snapshot_detail_url(
                snapshot_archive_path(snapshot),
                output_path=output_path,
                request=request,
                config=request_config,
            )

        def snapshot_display_url(url: str) -> str:
            url = str(url or "")
            return url if len(url) <= 96 else f"{url[:93]}..."

        # A single snapshot can be open on either the admin or replay host.
        # Keep admin previews same-origin for first-paint detection and the
        # worker's thumbnail route while the original is still uploading.
        admin_previews = is_admin and host_matches(request.get_host(), get_admin_host(request=request, config=request_config))
        api_base = get_api_base_url(request=request, config=request_config) if scoped_snapshot and not admin_previews else ""

        def favicon_url(snapshot, result, output_paths=None):
            if result is None:
                if admin_previews and snapshot["status"] == Snapshot.StatusChoices.STARTED:
                    # The shared domain endpoint only serves public captures.
                    # Resolve prior icons lazily under the viewer's permissions
                    # so a private capture can use its own host's previous icon.
                    return reverse("admin:core_snapshot_preview", args=(snapshot["id"],), query={"favicon": 1})
                return domain_favicon_url(snapshot["url"])
            # Active snapshots already resolved their manifests for the plugin
            # list. A screencast can also come from outside that list.
            path = output_paths[result.id] if output_paths is not None else result.embed_path_db(output_file_map=result.output_files)
            path = path or get_plugin_default_output_path(result.plugin)
            if not path:
                return ""
            if admin_previews:
                # The admin preview can reach the capture worker before the
                # icon is available on shared storage.
                return reverse(
                    "admin:core_snapshot_preview",
                    args=(snapshot["id"], result.plugin, path.removeprefix(f"{result.plugin}/")),
                    query={"thumbnail": 1, "v": str(result.id)},
                )
            return snapshot_output_url(snapshot, path) + f"?_abx_rev={result.id}"

        preview_routes = {}
        for name in get_snapshot_role_names("live_preview"):
            route = get_plugin_catalog()[get_plugin_name(name)].config.snapshot_live_preview_route
            if not route.strip():
                raise ValueError(f"{name}: snapshot_live_preview_route must name a registered route")
            preview_routes[name] = route
        preview_order = {name: rank for rank, name in enumerate(preview_routes)}
        running_previews = {}
        navigating = set()
        latest_hook = {}

        def screencast_frame_url(snapshot_id: str) -> str:
            preview = running_previews.get(snapshot_id)
            if preview is None:
                return ""
            _rank, started_at, plugin, machine = preview
            # File existence/freshness belongs to the image request, never to
            # the one-second JSON poll (archive storage may be remote).
            from archivebox.misc.db import is_postgres

            route = preview_routes[plugin]
            # The balancer can send the JPEG request to a different server
            # than this poll. Address the runner even when this poll is local.
            if plugin == "chrome_screencast" and is_postgres():
                route = "api-1:peer_screencast"
            path = reverse(route, kwargs={"snapshot_id": snapshot_id})
            rel = f"{path}?v={int(now.timestamp())}&after={started_at.timestamp()}&machine={machine}"
            return f"{api_base}{rel}" if api_base else rel

        machine_id, orchestrator_pid, orchestrator_running = _sampled_runner() if detail_key else _runner()

        def count_header():
            # Global, crawl and snapshot panels all show the same header for
            # an admin. Scope the expensive aggregates by what they may see,
            # independently of which tree or overflow bucket they opened.
            crawl_counts = Crawl.status_counts(header_crawl_scope, (Crawl.StatusChoices.QUEUED, Crawl.StatusChoices.STARTED))
            recent = header_crawl_scope.filter(created_at__gte=now - timedelta(days=1)).count()
            queued = header_snapshot_scope.filter(status=Snapshot.StatusChoices.QUEUED).count()
            # Every finished hook leaves a dead STARTED index entry until vacuum.
            # Even an OR with queued work can read all those pages on every poll.
            # Drive the second lookup from live processes via unique process_id.
            # The totals below already select STARTED and ignore terminal states.
            results = (
                header_archiveresult_scope.order_by()
                .values("status", "plugin", "snapshot__status", "snapshot__crawl__status")
                .annotate(count=Count("*"))
            )
            waiting = results.filter(status=ArchiveResult.StatusChoices.QUEUED)
            running = Process.objects.filter(status=Process.StatusChoices.RUNNING).order_by().values("pk")
            live = results.filter(process_id__in=running).exclude(status=ArchiveResult.StatusChoices.QUEUED)
            result_counts = list(waiting.union(live, all=True))
            return crawl_counts, recent, queued, result_counts

        if detail_key and header_key:
            with _header_locks[hash(header_key) % len(_header_locks)]:
                counts = cache.get_or_set(f"{header_key}:counts", count_header, timeout=5)
        else:
            counts = count_header()
        assert counts is not None
        crawl_counts, crawls_recent, snapshots_queued, result_counts = counts
        crawls_queued = crawl_counts.get(Crawl.StatusChoices.QUEUED, 0)
        crawls_active = crawl_counts.get(Crawl.StatusChoices.STARTED, 0)
        paused_crawl_cutoff = now - timedelta(hours=12)
        # Build hierarchical active crawls with nested snapshots and archive results.
        # Keep extra queued rows out of the window that loads snapshot and hook details.
        max_displayed_crawls = 3
        max_displayed_snapshots = 20
        # One explicitly opened bucket may show one additional window. Other
        # crawls and ordinary one-second polls keep the same shared budget.
        expanded_snapshot_bucket = request.GET.get("more_snapshots", "")
        # A collapsed monitor shows only the header counts. Skip the tree.
        include_tree = request.GET.get("tree") != "0"

        # pause_for_limit stamps the crawl and the work it blocked together.
        # A manual pause updates them separately, even when a budget is full.
        blocked_snapshots = snapshot_scope.filter(
            crawl_id=OuterRef("pk"),
            status=Snapshot.StatusChoices.PAUSED,
            modified_at=OuterRef("modified_at"),
        )
        crawl_scope = crawl_scope.annotate(
            limit_paused=Case(When(status=Crawl.StatusChoices.PAUSED, then=Exists(blocked_snapshots)), default=Value(False)),
        )
        active_crawl_fields = (
            "id",
            "limit_paused",
            "created_at",
            "created_by_id",
            "modified_at",
            "urls",
            "config",
            "max_depth",
            "tags_str",
            "persona_id",
            "status",
            "retry_at",
            "label",
            "schedule_id",
            "created_by__id",
            "created_by__username",
        )
        # Start with runnable children, not every historical snapshot belonging
        # to a paused crawl. These uncorrelated subqueries run once per poll.
        due_paused_snapshots = (
            snapshot_scope.filter(
                status__in=Snapshot.RUNNABLE_STATES,
                retry_at__lte=now,
            )
            .order_by()
            .values("crawl_id")
        )
        queued_paused_results = (
            archiveresult_scope.filter(
                status=ArchiveResult.StatusChoices.QUEUED,
            )
            .order_by()
            .values("snapshot__crawl_id")
        )
        crawl_sections = (
            (Crawl.StatusChoices.STARTED, crawl_scope.filter(status=Crawl.StatusChoices.STARTED), crawls_active),
            (
                Crawl.StatusChoices.PAUSED,
                crawl_scope.filter(status=Crawl.StatusChoices.PAUSED).filter(
                    Q(created_at__gte=paused_crawl_cutoff) | Q(id__in=due_paused_snapshots) | Q(id__in=queued_paused_results),
                ),
                None,
            ),
            (Crawl.StatusChoices.QUEUED, crawl_scope.filter(status=Crawl.StatusChoices.QUEUED), crawls_queued),
        )
        # The interactive tree needs every running header, but only one set
        # of URLs, config, snapshot cards and hook history. Keep the original
        # bounded window for API clients which request all details together.
        expanded_crawl = request.GET.get("expanded_crawl")
        header_fields = ("id", "created_at", "created_by_id", "created_by__username", "status", "label", "schedule_id", "seed")
        active_crawls_list = []
        hidden_crawls = []
        queued_crawls = []

        def retry_deadline(row):
            # A parked queue uses a sentinel rather than a scheduled retry.
            due = row.get("retry_at")
            if is_admin and row["status"] == Crawl.StatusChoices.QUEUED and due and now < due < RETRY_AT_MAX:
                return int(due.timestamp() * 1000)
            return None

        def add_section(status, section_scope, section_total):
            nonlocal queued_crawls
            limit = max(0, max_displayed_crawls - len(active_crawls_list))
            if expanded_crawl is not None:
                # Only read the start of a potentially huge import for the
                # collapsed headers, in the same query as the counts' IDs.
                section_scope = section_scope.annotate(seed=Substr("urls", 1, _SEED_PREVIEW_LENGTH + 1))
            if expanded_crawl is not None and status == Crawl.StatusChoices.STARTED:
                # Heartbeats change modified_at. Keep parallel rows stationary under the pointer.
                active_crawls_list.extend(section_scope.values(*header_fields).order_by("id"))
                return
            fields = header_fields if expanded_crawl is not None else active_crawl_fields
            if status == Crawl.StatusChoices.QUEUED and expanded_crawl is not None and is_admin:
                # Limit IDs before reading seeds or probing history. Editing a job
                # changes modified_at, but shouldn't move it between the two ends.
                queue_ids = section_scope.order_by("-created_at", "-id").values_list("id", flat=True)
                # The normal cards take their slots from the same ten queued
                # jobs. Only the split between detailed and sparse data varies.
                window = list(queue_ids[:11])
                # A cached header count can lag the tree. Look ahead one ID so
                # short queues need neither a second slice nor a "more" link.
                if len(window) > 10:
                    newest = window[:5]
                    oldest = list(queue_ids.reverse().exclude(id__in=newest)[:5])
                    window = newest + oldest[::-1]
                    if detail_key:
                        section_total = section_scope.count()
                else:
                    section_total = len(window)
                # Submission may create queued snapshots before any work starts.
                # Recovery can put them back in that state after a hook ran.
                children = snapshot_scope.filter(crawl_id=OuterRef("pk"))
                started_children = children.filter(status__in=[Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.SEALED])
                interrupted = children.filter(Q(downloaded_at__isnull=False) | Q(archiveresult__start_ts__isnull=False))
                # Short-circuit on the (crawl, status) index before considering
                # hook history, even for a very large partially finished import.
                headers = section_scope.filter(pk__in=window).annotate(
                    has_started=Case(When(Exists(started_children), then=Value(True)), default=Exists(interrupted)),
                )
                by_id = {row["id"]: row for row in headers.values(*fields, "has_started", "retry_at")}
                ordered = [by_id[pk] for pk in window if pk in by_id]
                rows = ordered[:limit]
                # Keep the preview in its original slot. Only the selected
                # row joins the detail query, without consuming another slot.
                active_crawls_list.extend(row for row in ordered[limit:] if str(row["id"]) == expanded_crawl)
                queued_crawls = [
                    {
                        "id": str(row["id"]),
                        "domains": _crawl_domains(row["seed"]),
                        "source": _crawl_source(row),
                        "created_by": row["created_by__username"],
                        "started": row["created_at"].isoformat(),
                        "has_started": row["has_started"],
                        "retry_at": retry_deadline(row),
                    }
                    for row in ordered[limit:]
                ]
            else:
                rows = list(section_scope.values(*fields).order_by("-modified_at")[:limit]) if limit else []
            active_crawls_list.extend(rows)
            if len(rows) == limit and not crawl_id_filter and not scoped_snapshot:
                # Paused crawls have no stored count, and counting them scans every
                # due snapshot; the "N hidden" note may trail by a few seconds.
                if section_total is None:
                    scope_key = f"{request.user.pk}:{is_admin}:{crawl_id_filter}:{scoped_snapshot.pk if scoped_snapshot else ''}"
                    section_total = cache.get_or_set(f"progress-paused-crawls:{scope_key}", section_scope.count, timeout=10)
                assert section_total is not None
                hidden = section_total - len(rows)
                if status == Crawl.StatusChoices.QUEUED:
                    hidden -= len(queued_crawls)
                if hidden > 0:
                    hidden_crawls.append(
                        {"status": status, "count": hidden, "url": f"/admin/crawls/crawl/?status__exact={status}"},
                    )

        if include_tree:
            for section in crawl_sections:
                add_section(*section)
        if expanded_crawl is not None and active_crawls_list:
            running = [row for row in active_crawls_list if row["status"] == Crawl.StatusChoices.STARTED]
            ids = {str(row["id"]) for row in active_crawls_list}
            if expanded_crawl and expanded_crawl not in ids:
                expanded_crawl = str(active_crawls_list[0]["id"]) if len(running) <= 1 else ""
            if expanded_crawl:
                details = crawl_scope.filter(pk=expanded_crawl).values(*active_crawl_fields).first()
                if details:
                    next(row for row in active_crawls_list if str(row["id"]) == expanded_crawl).update(details)
        for crawl in active_crawls_list:
            crawl["id"] = str(crawl["id"])
            if crawl.get("persona_id"):
                crawl["persona_id"] = str(crawl["persona_id"])
        persona_details_by_id: dict[str, dict[str, str]] = {}
        persona_details_by_name: dict[str, dict[str, str]] = {}
        detailed_crawls = [crawl for crawl in active_crawls_list if "config" in crawl]
        detailed_crawl_ids = [crawl["id"] for crawl in detailed_crawls]
        persona_ids = {crawl["persona_id"] for crawl in detailed_crawls if crawl["persona_id"]}
        persona_names = {"Default"} if any(not crawl["persona_id"] for crawl in detailed_crawls) else set()
        if persona_ids or persona_names:
            from archivebox.personas.models import Persona

            for persona in Persona.objects.filter(Q(id__in=persona_ids) | Q(name__in=persona_names)).only("id", "name"):
                persona_details = {
                    "name": persona.name,
                    "admin_url": f"/admin/personas/persona/{persona.pk}/change/",
                }
                persona_details_by_id[str(persona.id)] = persona_details
                persona_details_by_name[persona.name] = persona_details
        active_crawl_ids = [crawl["id"] for crawl in active_crawls_list]
        snapshot_counts_by_crawl: dict[str, dict[str, int]] = {str(crawl_id): {} for crawl_id in active_crawl_ids}
        hidden_snapshots_by_crawl: dict[str, list[dict[str, object]]] = {str(crawl_id): [] for crawl_id in active_crawl_ids}
        active_snapshot_scope = snapshot_scope.filter(crawl_id__in=active_crawl_ids)
        if active_crawl_ids:
            # The existing (crawl, status, modified_at) index covers these counts.
            # Byte totals and cancellation details require table reads, so sample
            # those separately and share cached values between viewer tabs.
            for row in active_snapshot_scope.order_by().values("crawl_id", "status").annotate(count=Count("*")):
                crawl_id = str(row["crawl_id"])
                snapshot_counts_by_crawl[crawl_id][row["status"]] = row["count"]

        crawl_process_pids: dict[str, int] = {}
        snapshot_process_pids: dict[str, int] = {}
        process_records_by_crawl: dict[str, list[tuple[dict[str, object], object | None]]] = {}
        process_records_by_snapshot: dict[str, list[tuple[dict[str, object], object | None]]] = {}
        seen_process_records: set[str] = set()
        crawls_by_id = {str(crawl["id"]): crawl for crawl in active_crawls_list}
        started_snapshot_fields = (
            "id_str",
            "depth",
            "config__RETRY_PLUGINS",
            "config__PLUGINS",
            "created_at",
            "modified_at",
            "url",
            "timestamp",
            "bookmarked_at",
            "crawl_id_str",
            "title",
            "downloaded_at",
            "fs_version",
            "status",
            "retry_at",
        )
        queued_snapshot_fields = (
            "id_str",
            "url",
            "crawl_id_str",
            "title",
            "status",
            "retry_at",
            # A QUEUED row whose hooks already spawned (or ?all_plugins=1) gets
            # the full payload, whose view_url needs the archive path columns.
            "fs_version",
            "timestamp",
            "bookmarked_at",
            "created_at",
        )
        # Reserve space for started URLs first. Fetch the queued tail now
        # because hooks can spawn before their snapshot leaves QUEUED.
        started_windows = []
        queued_snapshots = []
        remaining_snapshots = max_displayed_snapshots
        for status in (Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.QUEUED):
            for crawl_id in detailed_crawl_ids:
                total = snapshot_counts_by_crawl[crawl_id].get(status, 0)
                expanded = expanded_snapshot_bucket == f"{crawl_id}:{status}"
                limit = min(total, remaining_snapshots + (max_displayed_snapshots if expanded else 0))
                remaining_snapshots = max(0, remaining_snapshots - limit)
                if total > limit:
                    hidden_snapshots_by_crawl[crawl_id].append(
                        {
                            "status": status,
                            "count": total - limit,
                            "url": f"/admin/core/snapshot/?crawl_id__exact={crawl_id}&snapshot_status={status}",
                        },
                    )
                if not limit:
                    continue
                rows = active_snapshot_scope.filter(crawl_id=crawl_id, status=status).annotate(
                    id_str=Cast("id", CharField()),
                    crawl_id_str=Cast("crawl_id", CharField()),
                )
                if status == Snapshot.StatusChoices.STARTED:
                    started_windows.append((rows, limit, total))
                else:
                    queued_snapshots.extend(
                        sorted(rows.values(*queued_snapshot_fields).order_by("modified_at")[:limit], key=lambda row: row["id_str"]),
                    )

        # Worker counts and screencasts cover every started crawl/snapshot, not
        # just the displayed window (and still work when the tree is skipped).
        worker_snapshot_crawls = {
            str(snapshot_id).replace("-", ""): str(crawl_id).replace("-", "")
            for snapshot_id, crawl_id in header_snapshot_scope.filter(status=Snapshot.StatusChoices.STARTED).values_list("id", "crawl_id")
        }
        worker_snapshot_crawls.update((row["id_str"].replace("-", ""), row["crawl_id_str"].replace("-", "")) for row in queued_snapshots)
        # The running crawl heartbeats modified_at, so it is always among the
        # displayed started crawls; no separate started-crawl query needed.
        worker_crawl_ids = set(worker_snapshot_crawls.values()) | set(crawls_by_id)
        process_value_fields = (
            "id",
            "machine_id",
            "parent_id",
            "process_type",
            "status",
            "pwd",
            "cmd",
            "pid",
            "exit_code",
            "started_at",
            "ended_at",
            "modified_at",
        )

        # A restart resumes the same snapshot, including its old result rows.
        # A previous runner's tab closing says nothing about the new browser.
        # Scope only live progress, leaving saved results and files intact.
        archiveresult_scope = archiveresult_scope.exclude(
            process__parent__process_type=Process.TypeChoices.ORCHESTRATOR,
            process__parent__status=Process.StatusChoices.EXITED,
        )

        current_processes = Process.objects.exclude(
            parent__process_type=Process.TypeChoices.ORCHESTRATOR,
            parent__status=Process.StatusChoices.EXITED,
        )

        def process_scope(ids):
            if not ids:
                return Process.objects.none()
            return current_processes.filter(
                pwd__regex="|".join(dict.fromkeys(ids)),
                process_type__in=[
                    Process.TypeChoices.HOOK,
                    Process.TypeChoices.BINARY,
                ],
            )

        show_crawl_usage = is_admin and not scoped_snapshot and bool(detailed_crawl_ids)
        # Reuse the worker inventory join. A peer PID can belong to a
        # completely unrelated process on the server handling this poll.
        usage_fields = ("machine__stats__crawl_usage",) if show_crawl_usage else ()
        running_processes = (
            process_scope([*worker_crawl_ids, *worker_snapshot_crawls])
            .filter(status=Process.StatusChoices.RUNNING)
            .values("machine__guid", "machine__hostname", *usage_fields, *process_value_fields)
        )
        running_worker_ids: set[str] = set()
        running_snapshot_ids: set[str] = set()
        running_crawls: dict[str, str] = {}
        crawl_usage = {}
        setup_dirs = {}
        setup_runners = {}
        # The current capture attempt began when its earliest live hook did
        # (background hooks such as the chrome tab span the whole attempt).
        # Snapshot timestamps cannot say this: created_at predates any queue
        # wait and downloaded_at is only set once a capture completes.
        attempt_started_at_by_snapshot: dict[str, datetime] = {}
        for proc in running_processes.iterator(chunk_size=64):
            if not proc["pwd"]:
                continue
            path_parts = [path_part.replace("-", "") for path_part in reversed(Path(proc["pwd"]).parts)]
            snapshot_id = next((path_part for path_part in path_parts if path_part in worker_snapshot_crawls), "")
            crawl_id = (
                worker_snapshot_crawls[snapshot_id]
                if snapshot_id
                else next((path_part for path_part in path_parts if path_part in worker_crawl_ids), "")
            )
            if not crawl_id:
                continue
            running_worker_ids.add(str(proc["id"]))
            running_crawls[crawl_id] = proc["machine__hostname"]
            if show_crawl_usage and crawl_id in detailed_crawl_ids and crawl_id not in crawl_usage:
                sample = caches["thumbnails"].get(f"live:crawl:{crawl_id}") or (proc["machine__stats__crawl_usage"] or {}).get(crawl_id)
                crawl_usage[crawl_id] = sample if sample and abs(now.timestamp() - sample["sampled_at"]) < 20 else {}
            if not snapshot_id and crawl_id in detailed_crawl_ids and proc["process_type"] == Process.TypeChoices.HOOK:
                # The capture node's mount point can differ from the web node's.
                setup_dirs[crawl_id] = Path(proc["pwd"]).parent
                setup_runners[crawl_id] = (proc["machine_id"], proc["parent_id"])
            if snapshot_id:
                running_snapshot_ids.add(snapshot_id)
                if proc["started_at"]:
                    attempt_started_at_by_snapshot[snapshot_id] = min(
                        proc["started_at"],
                        attempt_started_at_by_snapshot.get(snapshot_id, proc["started_at"]),
                    )
            # The worker inventory is global for the header, even when the
            # viewer is authorized to see only one snapshot in the tree.
            if not include_tree or crawl_id not in crawls_by_id or (scoped_snapshot and snapshot_id != str(scoped_snapshot.pk)):
                continue
            _plugin, _label, phase, _hook_name = _process_label(proc["cmd"])
            if admin_previews and phase == "snapshot" and snapshot_id and proc["started_at"]:
                # The recorder starts on about:blank. Navigation may paint
                # before its result is saved, even on a slow or failed load.
                if _plugin == "chrome" and "chrome_navigate" in _hook_name:
                    navigating.add(snapshot_id)
                if snapshot_id not in latest_hook or proc["started_at"] > latest_hook[snapshot_id][0]:
                    latest_hook[snapshot_id] = (proc["started_at"], _label)
            if _plugin in preview_routes and snapshot_id and proc["started_at"]:
                # CDP sends frames only when the page changes. Keep a still
                # frame visible for its live capture, never for a previous run.
                # This query already selects RUNNING rows; trust the runner's
                # recorded state instead of probing its PID during every poll.
                preview = (-preview_order[_plugin], proc["started_at"], _plugin, proc["machine__guid"][:8])
                running_previews[snapshot_id] = max(preview, running_previews.get(snapshot_id, preview))
            # Only the producing node owns this PID. Frame requests can use
            # the producer's machine directory on a shared collection.
            if proc["machine_id"] != machine_id:
                continue
            if crawl_id and proc["pid"]:
                crawl_process_pids.setdefault(crawl_id, proc["pid"])
            if phase == "snapshot" and snapshot_id and proc["pid"]:
                snapshot_process_pids.setdefault(snapshot_id, proc["pid"])

        # Use the same live processes as the header. In a breadth-first
        # crawl, newer URLs waiting for a tab can fill the entire window.
        # Only rank when the window overflows. Heartbeats must never
        # reorder visible rows under the pointer.
        snapshots = []
        for rows, limit, total in started_windows:
            if total > limit and running_snapshot_ids:
                rows = rows.alias(live=Q(pk__in=running_snapshot_ids)).order_by("-live", "id")
                # A tab can be outside the 20-card window on a busy node.
                # Keep the selected snapshot inside the same bounded window.
                if focus_snapshot in running_previews:
                    rows = rows.alias(focused=Q(pk=focus_snapshot)).order_by("-focused", "-live", "id")
            else:
                rows = rows.order_by("id" if expanded_crawl is not None else "-modified_at")
            snapshots.extend(sorted(rows.values(*started_snapshot_fields)[:limit], key=lambda row: row["id_str"]))
        snapshots.extend(queued_snapshots)
        for snapshot in snapshots:
            # Process.pwd points at Snapshot.output_dir, which uses CompactUUID
            # hex path components. Keep progress IDs compact too so process rows
            # can be matched without carrying dashed/undashed variants.
            snapshot["id"] = str(snapshot.pop("id_str")).replace("-", "")
            snapshot["crawl_id"] = str(snapshot.pop("crawl_id_str")).replace("-", "")
        snapshots_by_id = {str(snapshot["id"]): snapshot for snapshot in snapshots}
        displayed_snapshots_by_crawl: dict[str, list[dict]] = {str(crawl_id): [] for crawl_id in active_crawl_ids}
        # Within each group keep ID order across lease heartbeats. Put
        # active URLs above the fold even with many parked siblings.
        snapshots.sort(key=lambda row: row["id"] not in running_snapshot_ids)
        for snapshot in snapshots:
            crawl_snapshots = displayed_snapshots_by_crawl.setdefault(str(snapshot["crawl_id"]), [])
            crawl_snapshots.append(snapshot)
        displayed_snapshot_ids = [
            snapshot["id"] for crawl_snapshots in displayed_snapshots_by_crawl.values() for snapshot in crawl_snapshots
        ]
        detailed_snapshot_ids = [snapshot["id"] for snapshot in snapshots if snapshot["status"] != Snapshot.StatusChoices.QUEUED]
        # A setup daemon can span days. Exact plugin directories use the
        # (process_type, worker_type, pwd, started_at) index on any web node
        # without widening the rolling snapshot history to the whole crawl.
        for crawl in detailed_crawls:
            if crawl["id"] not in setup_dirs:
                setup_dirs[crawl["id"]] = Crawl.output_dir_for(
                    crawl["id"],
                    crawl["created_at"],
                    crawl["created_by__username"],
                    crawl["urls"],
                )
        setup_plugins = {plugin.name for plugin, _ in get_plugin_catalog().hooks("CrawlSetup")} if setup_dirs else set()
        setup_paths = {str(directory / plugin) for directory in setup_dirs.values() for plugin in setup_plugins}
        setup_processes = (
            current_processes.filter(process_type=Process.TypeChoices.HOOK, worker_type="", pwd__in=setup_paths)
            .values(*process_value_fields)
            .order_by("-started_at")
        )
        recent_processes = (
            process_scope(displayed_snapshot_ids)
            .filter(machine_id=machine_id, modified_at__gte=now - timedelta(minutes=10))
            .values(*process_value_fields)
            .order_by("-modified_at")
        )

        archiveresults_by_snapshot: dict[str, list[ArchiveResult]] = {str(snapshot_id): [] for snapshot_id in detailed_snapshot_ids}
        if detailed_snapshot_ids:
            displayed_archiveresults = (
                archiveresult_scope.filter(snapshot_id__in=detailed_snapshot_ids)
                .select_related("process")
                .only(
                    "id",
                    "snapshot_id",
                    "plugin",
                    "hook_name",
                    "status",
                    "output_str",
                    "output_json",
                    "output_files",
                    "output_size",
                    "start_ts",
                    "end_ts",
                    "created_at",
                    "modified_at",
                    "process_id",
                    "process__id",
                    "process__pid",
                    "process__started_at",
                    "process__timeout",
                )
                .order_by("snapshot_id", "id")
            )
            for archiveresult in displayed_archiveresults:
                archiveresults_by_snapshot.setdefault(str(archiveresult.snapshot_id), []).append(archiveresult)

        def find_snapshot_for_process(proc_pwd: Path) -> dict | None:
            for path_part in reversed(proc_pwd.parts):
                snapshot = snapshots_by_id.get(path_part.replace("-", ""))
                if snapshot:
                    return snapshot
            return None

        def find_crawl_for_process(proc_pwd: Path) -> dict | None:
            for path_part in reversed(proc_pwd.parts):
                crawl = crawls_by_id.get(path_part.replace("-", ""))
                if crawl:
                    return crawl
            return None

        chrome_ready = {}
        for proc in chain(setup_processes.iterator(chunk_size=64), recent_processes.iterator(chunk_size=64)):
            # The event catalog builds capture schemas. A server with no
            # process history should not load it just to render the admin.
            from abx_dl.events import PROCESS_EXIT_SKIPPED

            if not proc["pwd"]:
                continue
            proc_pwd = Path(proc["pwd"])
            matched_snapshot = find_snapshot_for_process(proc_pwd)
            matched_crawl = (
                crawls_by_id.get(str(matched_snapshot["crawl_id"])) if matched_snapshot is not None else find_crawl_for_process(proc_pwd)
            )
            if matched_snapshot is not None:
                crawl_id, snapshot_id = str(matched_snapshot["crawl_id"]), str(matched_snapshot["id"])
            elif matched_crawl is not None:
                crawl_id, snapshot_id = str(matched_crawl["id"]), ""
            else:
                continue

            plugin, label, phase, hook_name = _process_label(proc["cmd"])
            if phase == "crawl":
                # Without a live daemon the newest setup row identifies the
                # runner. Don't mix a previous runner's wait with a new launch.
                runner = (proc["machine_id"], proc["parent_id"])
                if setup_runners.setdefault(crawl_id, runner) != runner:
                    continue

            record_scope = str(snapshot_id) if phase == "snapshot" and snapshot_id else str(crawl_id)
            # Newest attempt per hook only (rows arrive newest-first): a run
            # killed by a restart exits non-zero, and listing it beside its
            # successful rerun showed setup steps as failed that had passed.
            proc_key = f"{record_scope}:{plugin}:{label}"
            if proc_key in seen_process_records:
                continue
            seen_process_records.add(proc_key)

            status = (
                "started"
                if proc["status"] == Process.StatusChoices.RUNNING
                else (
                    "skipped"
                    if proc["exit_code"] == PROCESS_EXIT_SKIPPED or (phase == "binary" and proc["exit_code"] not in (None, 0))
                    else ("failed" if proc["exit_code"] not in (None, 0) else "succeeded")
                )
            )
            # Setup rows arrive newest start first, so only a wait that
            # followed this launch can mark it ready. The daemon keeps
            # running, but the badge stops timing once Chrome is reachable.
            ended_at = proc["ended_at"]
            if phase == "crawl" and plugin == "chrome":
                if label == "chrome wait" and proc["exit_code"] == 0 and ended_at:
                    chrome_ready[crawl_id] = ended_at
                elif label == "chrome launch" and status in ("started", "succeeded") and crawl_id in chrome_ready:
                    status = "succeeded"
                    ended_at = chrome_ready[crawl_id]
            payload: dict[str, object] = {
                "id": str(proc["id"]),
                "plugin": plugin,
                "label": label,
                "hook_name": hook_name,
                "status": status,
                "phase": phase,
                "source": "process",
                "process_id": str(proc["id"]),
            }
            if status == "started" and proc["pid"] and proc["machine_id"] == machine_id:
                payload["pid"] = proc["pid"]
            # Badge width encodes hook duration. Running hooks get their start
            # so the browser grows them between polls; finished ones a fixed span.
            if status == "started" and proc["started_at"]:
                payload["started_at"] = proc["started_at"].isoformat()
            elif proc["started_at"] and ended_at:
                payload["elapsed"] = round(max(0.0, (ended_at - proc["started_at"]).total_seconds()), 1)
            proc_started_at = proc["started_at"] or proc["modified_at"]
            proc_run_at = (
                proc_started_at
                if proc["status"] == Process.StatusChoices.RUNNING
                else (proc["ended_at"] or proc["modified_at"] or proc_started_at)
            )
            if phase == "snapshot" and snapshot_id:
                process_records_by_snapshot.setdefault(snapshot_id, []).append((payload, proc_run_at))
            elif crawl_id:
                process_records_by_crawl.setdefault(crawl_id, []).append((payload, proc_run_at))

        # Collection totals and per-crawl totals share one background worker
        # slot. Give an explicitly requested collection total first chance so
        # continuous crawl activity cannot keep the sidebar on a cold cache.
        telemetry = {"is_admin": is_admin}
        _add_telemetry(telemetry, request)

        # The list's provisional title, image and hook count arrive before
        # the dedicated extractors. Read only the bounded expanded cards from
        # scratch cache, never the archive or any of its output files.
        live_previews = caches["thumbnails"].get_many([f"live:{key}" for key in detailed_snapshot_ids]) if detailed_snapshot_ids else {}
        badge_icons = {}
        total_workers = len(running_worker_ids)
        # The header's "active" means captures in progress. STARTED rows also
        # include captures interrupted by a restart that wait for their crawl's
        # next turn; counting those showed e.g. 5 active while 2 were running.
        snapshots_active = len(running_snapshot_ids)
        # Breadth-first captures can keep their lease while waiting for a
        # browser slot. Count distinct URLs with live work across all nodes,
        # including rows outside the expanded crawl's display window.
        from archivebox.progressmonitor.collection import crawl_summary
        from archivebox.crawls.locks import rate_limited_crawls

        queued_ids = [str(c["id"]) for c in active_crawls_list if c["status"] == Crawl.StatusChoices.QUEUED]
        queued_ids.extend(row["id"] for row in queued_crawls)
        limited = rate_limited_crawls(queued_ids) if is_admin and queued_ids else {}
        for row in queued_crawls:
            if row["id"] in limited:
                row["rate_limited_until"] = limited[row["id"]]
        active_by_crawl = Counter(worker_snapshot_crawls[key] for key in running_snapshot_ids)

        def render_crawl(crawl):
            crawl_id = str(crawl["id"])
            crawl_snapshot_counts = snapshot_counts_by_crawl.get(crawl_id, {})
            total_snapshots = sum(crawl_snapshot_counts.values())
            completed_snapshots = crawl_snapshot_counts.get(Snapshot.StatusChoices.SEALED, 0)
            started_snapshots = crawl_snapshot_counts.get(Snapshot.StatusChoices.STARTED, 0)
            pending_snapshots = crawl_snapshot_counts.get(Snapshot.StatusChoices.QUEUED, 0)
            totals = crawl_summary(
                crawl_id,
                snapshot_id=scoped_snapshot.pk if scoped_snapshot is not None else None,
                completed=completed_snapshots,
                total=total_snapshots,
                active=show_crawl_usage and crawl_id in detailed_crawl_ids and bool(started_snapshots),
            )
            cancelled_snapshots = totals["cancelled"] if totals is not None else None
            # The runner creates snapshot rows progressively. Never add the
            # seed list to the queue: both include the same URLs.
            urls_count = (totals or {}).get("urls_count", 0)
            if is_admin and not scoped_snapshot and "urls" in crawl and not urls_count:
                urls_count = sum(1 for _, url in Crawl.iter_url_lines(crawl["urls"] or "") if url)
            queue_size = max(total_snapshots, urls_count)
            crawl_progress = int(completed_snapshots * 100 / queue_size) if queue_size else 0
            header = {
                "id": crawl_id,
                "status": crawl["status"],
                "is_paused": crawl["status"] == Crawl.StatusChoices.PAUSED,
                "started": crawl["created_at"].isoformat() if crawl["created_at"] else None,
                "progress": crawl_progress,
                "created_by": crawl["created_by__username"],
                "total_snapshots": total_snapshots,
                "urls_count": urls_count,
                "failed_snapshots": totals["failed"] if totals is not None else None,
                "rate_limited_until": limited.get(crawl_id),
                "retry_at": retry_deadline(crawl),
                "totals_sampled_at": totals["sampled_at"] if totals is not None else None,
                "cancelled_snapshots": cancelled_snapshots,
                "completed_snapshots": completed_snapshots,
                "started_snapshots": started_snapshots,
                "active_snapshots_count": active_by_crawl[crawl_id],
                "hostname": running_crawls.get(crawl_id) if is_admin else None,
                "pending_snapshots": pending_snapshots,
                "worker_pid": crawl_process_pids.get(crawl_id),
            }
            # A public snapshot can belong to a private crawl. Sibling seed
            # domains and submission metadata are for the admin monitor only.
            if is_admin:
                header["domains"] = _crawl_domains(crawl["seed"] if "seed" in crawl else crawl["urls"])
                header["source"] = _crawl_source(crawl)
                if "has_started" in crawl:
                    header["has_started"] = crawl["has_started"]
            if "config" not in crawl:
                return {**header, "collapsed": True, "active_snapshots": []}
            crawl_run_started_at = crawl["created_at"]
            crawl_setup_plugins = [
                payload
                for payload, proc_started_at in process_records_by_crawl.get(crawl_id, [])
                if is_current_run_timestamp(proc_started_at, crawl_run_started_at)
            ]
            crawl_setup_total = len(crawl_setup_plugins)
            crawl_setup_completed = sum(1 for item in crawl_setup_plugins if item.get("status") == "succeeded")
            crawl_setup_failed = sum(1 for item in crawl_setup_plugins if item.get("status") == "failed")
            crawl_setup_pending = sum(1 for item in crawl_setup_plugins if item.get("status") == "queued")
            crawl_screencast_url = ""
            crawl_screencast_link = ""

            # Get active snapshots for this crawl (already prefetched)
            active_snapshots_for_crawl = []
            default_selection = parse_plugin_selection(crawl["config"].get("PLUGINS")) or get_enabled_plugins(config=crawl["config"])
            displayed = displayed_snapshots_by_crawl[crawl_id]
            retry_history = {}
            if is_admin and scoped_snapshot is None:
                queued_rows = [row for row in displayed if row["status"] == Snapshot.StatusChoices.QUEUED]
                if queued_rows:
                    retry_history = snapshot_retry_history(crawl, queued_rows, now)
            for snapshot in displayed:
                snapshot_run_started_at = snapshot.get("downloaded_at") or snapshot.get("created_at")
                snapshot_process_started_at = snapshot.get("created_at")
                # Get archive results only for displayed active snapshots. Large crawls can
                # contain thousands of sealed snapshots, and prefetching all their results
                # makes the progress endpoint compete with the runner.
                snapshot_results = [
                    ar
                    for ar in archiveresults_by_snapshot.get(str(snapshot["id"]), [])
                    if archiveresult_matches_current_run(ar, snapshot_run_started_at)
                ]
                if snapshot["status"] == Snapshot.StatusChoices.QUEUED:
                    snapshot_results = []
                attempt_started_at = attempt_started_at_by_snapshot.get(str(snapshot["id"]))
                if attempt_started_at is not None:
                    # Every capture reruns all hooks from scratch. An unfinished
                    # row older than every live hook was left by an interrupted
                    # attempt and is superseded; finished rows keep showing the
                    # outputs on disk until this attempt overwrites them.
                    snapshot_results = [
                        ar
                        for ar in snapshot_results
                        if ar.status in ArchiveResult.FINAL_STATES or ar.start_ts is None or ar.start_ts >= attempt_started_at
                    ]

                # Keep earlier successful outputs available for previews, but
                # count and display just the latest result for each hook.
                latest_results = {(ar.plugin, ar.hook_name): ar for ar in snapshot_results}
                successful = [result for result in snapshot_results if result.status == ArchiveResult.StatusChoices.SUCCEEDED]
                favicon_result, icon_path = next(get_snapshot_role_outputs(successful, "list_icon"), (None, None))
                screenshot_result, image_path = next(get_snapshot_role_outputs(successful, "primary_preview"), (None, None))

                # Share each path within this response; subsequent requests read
                # fresh rows, including partial saves that do not touch modified_at.
                # Error/no-results messages can contain dots without naming a
                # file. Only successful legacy rows may use the path fallback;
                # any status can still link files declared by the hook.
                output_paths = {
                    ar.id: ar.embed_path_db(output_file_map=ar.output_files)
                    if ar.output_files or ar.status == ArchiveResult.StatusChoices.SUCCEEDED
                    else None
                    for ar in latest_results.values()
                }
                for preview, selected in ((favicon_result, icon_path), (screenshot_result, image_path)):
                    if preview is not None and (selected or preview.id not in output_paths):
                        output_paths[preview.id] = selected or preview.embed_path_db(output_file_map=preview.output_files)

                plugin_progress_values: list[int] = []
                all_plugins: list[dict[str, object]] = []
                # Report only the network code. Hook text may also contain a
                # signed destination URL, credentials or a full traceback.
                navigation_error = ""
                for result in latest_results.values():
                    if (
                        result.status == ArchiveResult.StatusChoices.FAILED
                        and result.plugin == "chrome"
                        and "chrome_navigate" in (result.hook_name or "")
                    ):
                        if match := NAVIGATION_ERROR.search(result.output_str or ""):
                            navigation_error = match[1]
                            break
                seen_process_ids = {str(ar.process_id) for ar in snapshot_results if ar.process_id}
                snapshot_title = (
                    str(snapshot["title"] or "")
                    if snapshot["status"] == Snapshot.StatusChoices.QUEUED
                    else Snapshot._normalize_title_candidate(snapshot["title"], snapshot_url=snapshot["url"])
                )
                expected_hooks, early_title, early_image = live_previews.get(f"live:{snapshot['id']}", (0, "", ""))
                if not expected_hooks and snapshot["status"] == Snapshot.StatusChoices.STARTED:
                    # PLUGINS="" means the crawl's enabled defaults. Counting
                    # just the first downloads made a parked URL look 100% done
                    # when another node served the next poll.
                    selection = parse_plugin_selection(snapshot["config__RETRY_PLUGINS"] or snapshot["config__PLUGINS"])
                    expected_hooks = _snapshot_hook_count(tuple(selection or default_selection))
                snapshot_preview_url = ""
                snapshot_preview_link = ""
                snapshot_screencast_url = ""
                snapshot_screencast_link = ""
                snapshot_fallback_urls: list[str] = []
                title_result = get_snapshot_role_result(snapshot_results, "title_source")
                if not snapshot_title and title_result is not None:
                    snapshot_title = Snapshot._normalize_title_candidate(title_result.output_str, snapshot_url=snapshot["url"])
                snapshot_title = snapshot_title or early_title
                snapshot_favicon_url = favicon_url(snapshot, favicon_result, output_paths)
                if screenshot_result is not None:
                    snapshot_preview_link = snapshot_view_url(snapshot)
                    screenshot_path = output_paths[screenshot_result.id] or get_plugin_default_output_path(screenshot_result.plugin)
                    if screenshot_path:
                        snapshot_preview_url = snapshot_output_url(snapshot, screenshot_path) + f"?_abx_rev={screenshot_result.id}"
                        snapshot_preview_link = snapshot_view_url(snapshot, screenshot_path)
                    if snapshot_favicon_url:
                        snapshot_fallback_urls.append(snapshot_favicon_url)
                elif early_image.startswith("data:image/jpeg;base64,"):
                    if admin_previews:
                        snapshot_preview_url = reverse(
                            "admin:core_snapshot_preview",
                            args=(snapshot["id"],),
                            query={"v": sha256(early_image.encode()).hexdigest()[:12]},
                        )
                        snapshot_preview_link = snapshot_view_url(snapshot)
                elif early_image:
                    snapshot_preview_url = snapshot_output_url(snapshot, early_image)
                    snapshot_preview_link = snapshot_view_url(snapshot, early_image)

                if snapshot["status"] == Snapshot.StatusChoices.STARTED:
                    snapshot_screencast_url = screencast_frame_url(str(snapshot["id"]))
                    snapshot_screencast_link = snapshot_view_url(snapshot) if snapshot_screencast_url else ""
                    if snapshot_screencast_url and not crawl_screencast_url:
                        crawl_screencast_url = snapshot_screencast_url
                        crawl_screencast_link = snapshot_screencast_link

                def plugin_sort_key(ar):
                    status_order = {
                        ArchiveResult.StatusChoices.STARTED: 0,
                        ArchiveResult.StatusChoices.QUEUED: 1,
                        ArchiveResult.StatusChoices.SUCCEEDED: 2,
                        ArchiveResult.StatusChoices.NORESULTS: 3,
                        ArchiveResult.StatusChoices.FAILED: 4,
                    }
                    return (status_order.get(ar.status, 5), ar.plugin, ar.hook_name or "")

                for ar in sorted(latest_results.values(), key=plugin_sort_key):
                    status = ar.status
                    process = ar.process_record
                    progress_value = 0
                    started_at = None
                    if status in (
                        ArchiveResult.StatusChoices.SUCCEEDED,
                        ArchiveResult.StatusChoices.FAILED,
                        ArchiveResult.StatusChoices.SKIPPED,
                        ArchiveResult.StatusChoices.NORESULTS,
                    ):
                        progress_value = 100
                    elif status == ArchiveResult.StatusChoices.STARTED:
                        started_at = ar.start_ts or (process.started_at if process else None)
                        timeout = process.timeout if process else 120
                        if started_at and timeout:
                            elapsed = max(0.0, (now - started_at).total_seconds())
                            progress_value = int(min(99, max(1, (elapsed / float(timeout)) * 100)))
                        else:
                            progress_value = 1
                    else:
                        progress_value = 0

                    plugin_progress_values.append(progress_value)
                    plugin, label, phase, hook_name = _hook_details(ar.hook_name or ar.plugin, plugin=ar.plugin)

                    plugin_payload = {
                        "id": str(ar.id),
                        "plugin": ar.plugin,
                        "label": label,
                        "hook_name": hook_name,
                        "phase": phase,
                        "status": status,
                        "process_id": str(process.id) if process else None,
                        "admin_url": f"/admin/core/archiveresult/{ar.id}/change/",
                    }
                    if navigation_error and status == ArchiveResult.StatusChoices.FAILED:
                        # Keep independent failures distinct, even if they
                        # happened in the same snapshot as a failed page load.
                        failure = ar.output_str or ""
                        if "Source navigation failed" in failure or "chrome_navigate" in hook_name or f"net::{navigation_error}" in failure:
                            plugin_payload["navigation_error"] = navigation_error
                            plugin_payload["dependent"] = "chrome_navigate" not in hook_name
                    if status in (ArchiveResult.StatusChoices.QUEUED, ArchiveResult.StatusChoices.PAUSED) and ar.plugin not in badge_icons:
                        badge_icons[ar.plugin] = get_plugin_icon(ar.plugin)
                    output_path = output_paths[ar.id]
                    if output_path:
                        plugin_payload["output_path"] = output_path
                        plugin_payload["output_url"] = snapshot_view_url(snapshot, output_path)
                    if status == ArchiveResult.StatusChoices.STARTED and process:
                        plugin_payload["pid"] = process.pid
                    if status == ArchiveResult.StatusChoices.STARTED:
                        plugin_payload["progress"] = progress_value
                        plugin_payload["timeout"] = process.timeout if process else 120
                        if started_at:
                            plugin_payload["started_at"] = started_at.isoformat()
                    elif ar.start_ts and ar.end_ts:
                        plugin_payload["elapsed"] = round(max(0.0, (ar.end_ts - ar.start_ts).total_seconds()), 1)
                    plugin_payload["source"] = "archiveresult"
                    all_plugins.append(plugin_payload)

                for proc_payload, proc_started_at in process_records_by_snapshot.get(str(snapshot["id"]), []):
                    if not is_current_run_timestamp(proc_started_at, snapshot_process_started_at):
                        continue
                    # Process commands include the executable extension, while
                    # abx-dl reports the hook's filename stem.
                    name = str(proc_payload["hook_name"])
                    plugin = proc_payload["plugin"]
                    if (
                        proc_payload["process_id"] in seen_process_ids
                        or (plugin, name) in latest_results
                        or (plugin, name.rsplit(".", 1)[0]) in latest_results
                    ):
                        continue
                    all_plugins.append(proc_payload)

                    proc_status = proc_payload.get("status")
                    if proc_status in ("succeeded", "failed", "skipped"):
                        plugin_progress_values.append(100)
                    elif proc_status == "started":
                        plugin_progress_values.append(1)
                    else:
                        plugin_progress_values.append(0)

                total_plugins = max(expected_hooks, len(all_plugins))
                completed_plugins = sum(1 for item in all_plugins if item.get("status") == "succeeded")
                failed_plugins = sum(1 for item in all_plugins if item.get("status") == "failed")
                pending_plugins = total_plugins - len(all_plugins) + sum(1 for item in all_plugins if item.get("status") == "queued")

                snapshot_progress = int(sum(plugin_progress_values) / total_plugins) if total_plugins else 0
                worker_state = "running" if str(snapshot["id"]) in running_snapshot_ids else "waiting"
                if (
                    snapshot["status"] == Snapshot.StatusChoices.STARTED
                    and str(snapshot["id"]) not in running_snapshot_ids
                    and not (snapshot["retry_at"] and snapshot["retry_at"] > now)
                ):
                    # No live hook and no runner renewing its lease: the
                    # capture was interrupted and waits to be started over.
                    worker_state = "interrupted"
                    attempt_started_at = None

                history = retry_history.get(snapshot["id"])
                if (
                    snapshot["status"] == Snapshot.StatusChoices.QUEUED
                    and not snapshot_process_pids.get(str(snapshot["id"]))
                    and not history
                ):
                    compact_snapshot: list[str | int | None] = [
                        str(snapshot["id"]),
                        snapshot_display_url(snapshot["url"]),
                    ]
                    until = rate_limit_until(request, snapshot["crawl_id"], snapshot["id"], snapshot["retry_at"])
                    # Reuse the list icon URL already resolved above. Never read
                    # archived bytes or ask the original site during a poll.
                    if snapshot_favicon_url:
                        compact_snapshot.extend((snapshot_title or "", "queued", until, snapshot_favicon_url))
                    elif until:
                        compact_snapshot.extend((snapshot_title or "", "queued", until))
                    elif snapshot_title:
                        compact_snapshot.append(snapshot_title)
                    active_snapshots_for_crawl.append(compact_snapshot)
                    continue

                snapshot_payload = {
                    "id": str(snapshot["id"]),
                    "url": snapshot_display_url(snapshot["url"]),
                    "title": snapshot_title,
                    "status": snapshot["status"],
                    "worker_state": worker_state,
                    "depth": snapshot.get("depth", 0),
                }
                if snapshot_favicon_url:
                    snapshot_payload["favicon_url"] = snapshot_favicon_url
                if history:
                    snapshot_payload["retry_history"] = history
                    until = rate_limit_until(request, snapshot["crawl_id"], snapshot["id"], snapshot["retry_at"])
                    # A single-URL job already has room for its ETA in the header.
                    if until and queue_size == 1 and header["retry_at"] == until:
                        header["rate_limited_until"] = until
                    elif until:
                        snapshot_payload["rate_limited_until"] = until
                if snapshot["status"] != Snapshot.StatusChoices.QUEUED or all_plugins or snapshot_process_pids.get(str(snapshot["id"])):
                    snapshot_payload.update(
                        {
                            "view_url": snapshot_view_url(snapshot),
                            "started": attempt_started_at.isoformat() if attempt_started_at else None,
                            "progress": snapshot_progress,
                            "total_plugins": total_plugins,
                            "completed_plugins": completed_plugins,
                            "failed_plugins": failed_plugins,
                            "navigation_error": navigation_error,
                            "pending_plugins": pending_plugins,
                            "all_plugins": all_plugins,
                        },
                    )
                    if snapshot_preview_url:
                        snapshot_payload["preview_url"] = snapshot_preview_url
                        snapshot_payload["preview_link"] = snapshot_preview_link
                    if snapshot_screencast_url:
                        snapshot_payload["screencast_url"] = snapshot_screencast_url
                        snapshot_payload["screencast_link"] = snapshot_screencast_link
                    if snapshot_fallback_urls:
                        snapshot_payload["preview_fallbacks"] = snapshot_fallback_urls
                    if snapshot_process_pids.get(str(snapshot["id"])):
                        snapshot_payload["worker_pid"] = snapshot_process_pids[str(snapshot["id"])]

                active_snapshots_for_crawl.append(snapshot_payload)

            # Check if crawl can start (for debugging stuck crawls)
            can_start = bool(crawl["urls"])
            # Imports store JSONL Snapshot records alongside plain URL lines.
            # Reuse the crawl parser so UI labels never expose serialized records
            # or comments, and stop after the first URL on large imported crawls.
            first_url = next((url for _line, url in Crawl.iter_url_lines(crawl["urls"]) if url), "")
            urls_preview = first_url[:60] or None
            crawl_tags = [tag.strip() for tag in (crawl["tags_str"] or "").replace("\n", ",").split(",") if tag.strip()]
            persona_details = persona_details_by_id.get(str(crawl["persona_id"])) if crawl["persona_id"] else None
            persona_name = persona_details["name"] if persona_details else "Default"
            persona_details = persona_details or persona_details_by_name.get(persona_name)
            crawl_label = (first_url or crawl_id)[:60]
            if not is_admin:
                # WHY: non-admins only reach this through one public/unlisted
                # snapshot (or its replay cookie on hostile snap-* JS). Its crawl
                # may be private: seed URLs, tags, and persona identity stay admin-only.
                crawl_label = str(scoped_snapshot.url)[:60] if scoped_snapshot is not None else ""
                urls_preview, crawl_tags, persona_name, persona_details = None, [], None, None
            first_snapshot_at = (totals or {}).get("first_snapshot_at")
            crawl_output_size = totals["bytes"] if totals is not None else None
            avg_snapshot_size = totals["bytes"] // totals["snapshots"] if totals and totals["snapshots"] else None
            # Use the runner's resolved limits when available. Before startup,
            # environment settings take precedence over the frozen crawl config.
            usage = crawl_usage.get(crawl_id, {})

            def limit(key):
                default = request_config.get(key)
                value = default if key in os.environ else crawl["config"].get(key, default)
                return int(usage.get("limits", {}).get(key, value) or 0)

            max_urls = limit("CRAWL_MAX_URLS")
            crawl_max_size = limit("CRAWL_MAX_SIZE")
            crawl_timeout = limit("CRAWL_TIMEOUT")
            snapshot_max_size = limit("SNAPSHOT_MAX_SIZE")
            # The CLI parses "750mb" as 750 * 1024². Compare usage in the
            # same units while preserving decimal limits set in the editor.
            crawl_base = 1024 if crawl_max_size and crawl_max_size % 1024**2 == 0 else 1000
            snapshot_base = 1024 if snapshot_max_size and snapshot_max_size % 1024**2 == 0 else 1000
            if show_crawl_usage:
                if usage:
                    header.update(
                        ram_bytes=usage["ram_bytes"],
                        ram_display=printable_filesize(usage["ram_bytes"]),
                        cpu_percent=usage["cpu_percent"],
                    )
                if totals and (totals.get("disk_bytes") or totals["snapshots"] == completed_snapshots):
                    disk = totals.get("disk_bytes", totals["bytes"])
                    header.update(disk_bytes=disk, disk_display=printable_filesize(disk, base=crawl_base))

            # Check if retry_at is in the future (would prevent worker from claiming)
            retry_at_future = crawl["retry_at"] > now if crawl["retry_at"] else False
            is_paused = crawl["status"] == Crawl.StatusChoices.PAUSED
            limit_stop_reason = ""
            if is_admin and not scoped_snapshot and crawl["limit_paused"] and first_snapshot_at:
                # Match the runner's priority at the pause instant. Time spent
                # paused must never turn a size stop into a timeout.
                if crawl_timeout > 0 and (crawl["modified_at"] - first_snapshot_at).total_seconds() >= crawl_timeout:
                    limit_stop_reason = "crawl_timeout"
                elif crawl_max_size > 0 and (crawl_output_size or 0) >= crawl_max_size:
                    limit_stop_reason = "crawl_max_size"
            seconds_until_retry = (
                0 if is_paused else int((crawl["retry_at"] - now).total_seconds()) if crawl["retry_at"] and retry_at_future else 0
            )
            # The serving node need not run the crawl. A peer may be between
            # hooks, still renewing its claim. A missing local PID is never
            # evidence that the runner crashed.
            crawl_worker_state = "running" if crawl_id in running_crawls else "waiting"
            if is_paused:
                crawl_worker_state = "paused"
            needs_runner = (
                request.user.is_superuser
                and crawl["status"] == Crawl.StatusChoices.STARTED
                and crawl_worker_state == "waiting"
                and not orchestrator_running
                and not running_worker_ids
                and not retry_at_future
                and bool(started_snapshots or pending_snapshots)
                and not any(row.get("retry_at") and row["retry_at"] > now for row in displayed_snapshots_by_crawl[crawl_id])
            )

            return {
                **header,
                "label": crawl_label,
                "persona": persona_name,
                "persona_admin_url": persona_details["admin_url"] if persona_details else None,
                "max_depth": crawl["max_depth"],
                "max_urls": max_urls,
                "max_crawl_size": crawl_max_size,
                "limit_stop_reason": limit_stop_reason,
                "crawl_timeout": crawl_timeout,
                "first_snapshot_at": first_snapshot_at.isoformat() if first_snapshot_at else None,
                "max_snapshot_size": snapshot_max_size,
                "max_crawl_size_display": printable_filesize(crawl_max_size, base=crawl_base) if crawl_max_size else "unlimited",
                "crawl_timeout_display": f"{crawl_timeout}s" if crawl_timeout else "unlimited",
                "max_snapshot_size_display": printable_filesize(snapshot_max_size, base=snapshot_base)
                if snapshot_max_size
                else "unlimited",
                "crawl_output_size": crawl_output_size,
                "active_time": (totals or {}).get("active_time"),
                "avg_snapshot_time": (totals or {}).get("avg_snapshot_time"),
                "avg_snapshot_size": avg_snapshot_size,
                "crawl_output_size_display": printable_filesize(crawl_output_size or 0) if totals is not None else "…",
                "avg_snapshot_size_display": printable_filesize(avg_snapshot_size, base=snapshot_base)
                if avg_snapshot_size is not None
                else "…",
                "tags": crawl_tags,
                "setup_plugins": crawl_setup_plugins,
                "setup_total_plugins": crawl_setup_total,
                "setup_completed_plugins": crawl_setup_completed,
                "setup_failed_plugins": crawl_setup_failed,
                "setup_pending_plugins": crawl_setup_pending,
                "screencast_url": crawl_screencast_url,
                "screencast_link": crawl_screencast_link,
                "active_snapshots": active_snapshots_for_crawl,
                "hidden_snapshots": hidden_snapshots_by_crawl.get(crawl_id, []),
                "can_start": can_start,
                "urls_preview": urls_preview,
                "retry_at_future": retry_at_future,
                "seconds_until_retry": seconds_until_retry,
                "worker_state": crawl_worker_state,
                "needs_runner": needs_runner,
            }

        active_crawls = [render_crawl(crawl) for crawl in active_crawls_list]
        payload = {
            "is_admin": is_admin,
            "scope": scope,
            "orchestrator_running": orchestrator_running,
            "orchestrator_pid": orchestrator_pid,
            "total_workers": total_workers,
            "crawls_active": crawls_active,
            "crawls_queued": crawls_queued,
            "crawls_recent": crawls_recent,
            "snapshots_active": snapshots_active,
            "snapshots_queued": snapshots_queued,
            **_result_status_counts(result_counts),
            "server_time": timezone.now().isoformat(),
        }
        if detail_key and header_key:
            cache.set(header_key, {k: v for k, v in payload.items() if k not in ("is_admin", "scope", "server_time")}, timeout=15)

        def add_tree():
            if badge_icons:
                payload["badge_icons"] = badge_icons
            payload["active_crawls"] = active_crawls
            payload["hidden_crawls"] = hidden_crawls
            if queued_crawls:
                payload["queued_crawls"] = queued_crawls
            # A saved screenshot often outlives the Chrome tab. Keep the most
            # recent one between batches, but never scan a crawl's history or
            # open image files on the polling path.
            preview_ids = set(running_previews)
            loaded_at = {}
            screenshots = {}
            if screenshots_only and active_crawl_ids:
                images = (
                    archiveresult_scope.filter(
                        snapshot__crawl_id__in=active_crawl_ids,
                        plugin__in=get_snapshot_role_names("primary_preview"),
                        status=ArchiveResult.StatusChoices.SUCCEEDED,
                        start_ts__gte=now - timedelta(minutes=2),
                        end_ts__isnull=False,
                    )
                    .only("snapshot_id", "plugin", "output_files", "output_str", "end_ts")
                    .order_by("-start_ts")[:max_displayed_snapshots]
                )
                for result in images:
                    key = str(result.snapshot_id)
                    if key in running_previews and result.end_ts < running_previews[key][1]:
                        continue
                    path = result.embed_path_db(output_file_map=result.output_files) or get_plugin_default_output_path(result.plugin)
                    if path and result.end_ts.timestamp() > loaded_at.get(key, 0):
                        loaded_at[key] = result.end_ts.timestamp()
                        screenshots[key] = (result.plugin, path)
                if screenshots:
                    preview_ids.add(max(loaded_at, key=loaded_at.__getitem__))
            # A recently saved screenshot in one crawl must not suppress
            # navigation events from every other Chrome tab in the cluster.
            live_ids = running_previews.keys() - screenshots.keys()
            if live_ids:
                # A cast starts before Chrome navigates. Even with every crawl
                # collapsed, fetch just the last successful load per live tab.
                # Ignore results from an earlier attempt at the same snapshot.
                navigations = (
                    archiveresult_scope.filter(
                        snapshot_id__in=live_ids,
                        plugin="chrome",
                        hook_name__contains="chrome_navigate",
                        status=ArchiveResult.StatusChoices.SUCCEEDED,
                        end_ts__isnull=False,
                    )
                    .order_by()
                    .values("snapshot_id")
                    .annotate(loaded_at=Max("end_ts"))
                )
                loaded_at.update(
                    {
                        str(row["snapshot_id"]): row["loaded_at"].timestamp()
                        for row in navigations
                        if row["loaded_at"] >= running_previews[str(row["snapshot_id"])][1]
                    },
                )

            # The 20-card window must never hide a live tab. Project missing
            # labels in one scoped query, without loading their hook histories.
            missing = preview_ids - snapshots_by_id.keys()
            if missing:
                for row in snapshot_scope.filter(pk__in=missing).values(
                    "id",
                    "crawl_id",
                    "url",
                    "title",
                    "fs_version",
                    "timestamp",
                    "bookmarked_at",
                    "created_at",
                    "status",
                ):
                    snapshots_by_id[str(row["id"])] = row
            if preview_ids:
                # Collapsed crawls omit card results. Fetch just the icon
                # manifests for the remaining tabs in one scoped query.
                missing_icons = preview_ids - archiveresults_by_snapshot.keys()
                if missing_icons:
                    for icon in (
                        archiveresult_scope.filter(
                            snapshot_id__in=missing_icons,
                            plugin__in=get_snapshot_role_names("list_icon"),
                            status=ArchiveResult.StatusChoices.SUCCEEDED,
                        )
                        .only("snapshot_id", "plugin", "status", "output_files", "output_str")
                        .order_by()
                    ):
                        archiveresults_by_snapshot.setdefault(str(icon.snapshot_id), []).append(icon)
                payload["screencasts"] = []
                for key in sorted(preview_ids):
                    row = snapshots_by_id.get(key)
                    if not row or (row["status"] != Snapshot.StatusChoices.STARTED and key not in screenshots):
                        continue
                    image_url = ""
                    if key in screenshots:
                        plugin, path = screenshots[key]
                        image_url = (
                            reverse(
                                "admin:core_snapshot_preview",
                                args=(key, plugin, path.removeprefix(f"{plugin}/")),
                                query={"thumbnail": 1, "v": loaded_at[key]},
                            )
                            if admin_previews
                            else snapshot_output_url(row, path) + f"?v={loaded_at[key]}"
                        )
                    # Wget can publish a page cover well before Chrome's
                    # listeners attach. Fetch it on demand, never in this poll.
                    cover_url = ""
                    preview = running_previews.get(key)
                    icon_url = favicon_url(row, get_snapshot_role_result(archiveresults_by_snapshot.get(key, ()), "list_icon"))
                    if admin_previews and preview and preview[2] == "chrome_screencast" and key not in loaded_at and key not in navigating:
                        cover_url = reverse(
                            "admin:core_snapshot_preview",
                            args=(key,),
                            query={"after": preview[1].timestamp()},
                        )
                    payload["screencasts"].append(
                        {
                            "id": key,
                            "crawl_id": str(row["crawl_id"]),
                            "title": row["title"] or live_previews.get(f"live:{key}", (0, "", ""))[1],
                            "url": row["url"],
                            "favicon_url": icon_url,
                            "active": key in running_previews,
                            "status": row["status"],
                            "screencast_url": "" if image_url else screencast_frame_url(key),
                            "preview_url": image_url,
                            "cover_url": cover_url,
                            "hook": latest_hook[key][1] if key in latest_hook else "",
                            "loaded_at": loaded_at.get(key),
                            "screencast_link": snapshot_view_url(row),
                        },
                    )

        if include_tree:
            add_tree()
        payload.update(telemetry)
        try:
            import ujson

            response = HttpResponse(ujson.dumps(payload), content_type="application/json")
        except ImportError:
            response = JsonResponse(payload)
        if detail_key:
            cache.set(detail_key, response.content, timeout=2)
        # The view's own time per poll, readable in browser devtools on any deployment.
        response["Server-Timing"] = f"progress;dur={(time.perf_counter() - started) * 1000:.1f}"
        return response
    except (DatabaseError, OSError, RuntimeError, TypeError, ValueError) as e:
        error_payload = {
            "error": str(e),
            "orchestrator_running": False,
            "total_workers": 0,
            "crawls_active": 0,
            "crawls_queued": 0,
            "crawls_recent": 0,
            "snapshots_active": 0,
            "snapshots_queued": 0,
            "archiveresults_active": 0,
            "archiveresults_queued": 0,
            "downloads_active": 0,
            "downloads_queued": 0,
            "indexing_active": 0,
            "indexing_queued": 0,
            "active_crawls": [],
            "server_time": timezone.now().isoformat(),
        }
        if settings.DEBUG:
            import traceback

            error_payload["traceback"] = traceback.format_exc()
        return JsonResponse(error_payload, status=500)
    finally:
        if detail_lock is not None:
            detail_lock.release()
