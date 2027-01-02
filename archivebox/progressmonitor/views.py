__package__ = "archivebox.progressmonitor"

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
import os
import re
import socket
import time
from datetime import datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from itertools import chain
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache, caches
from django.db import DatabaseError
from django.db.models import Case, Count, Exists, Max, OuterRef, Q, QuerySet, Value, When
from django.db.models.functions import Substr
from django_live_progress.tree import DisplayedTasks, ProcessSteps, Row, StepProgress, StepResults, TaskWindow, job_window
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django_live_progress.views import cached_counts, progress_response
from django_abx_model_workers.live import WorkerStatus, queue_status, runner_status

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
from django_abx_plugins.selection import parse_plugin_selection
from archivebox.progressmonitor.collection import NAVIGATION_ERROR, rate_limit_until, snapshot_retry_history
from archivebox.workers.models import RETRY_AT_MAX


_SEED_PREVIEW_LENGTH = 4096


class Preview(NamedTuple):
    rank: int
    started_at: datetime
    source: str
    machine: str


class Previews:
    """Select one live source per task and retain the latest saved image between batches."""

    def __init__(self, sources: Iterable[str]):
        self._order = {name: -rank for rank, name in enumerate(sources)}
        self.running: dict[str, Preview] = {}
        self.latest: dict[str, tuple[datetime, str]] = {}
        self.images: dict[str, tuple[str, str]] = {}
        self.loaded_at: dict[str, float] = {}

    def record(self, key: str, source: str, started: datetime, machine: str, *, label: str | None = None) -> None:
        if label is not None and (key not in self.latest or started > self.latest[key][0]):
            self.latest[key] = (started, label)
        if source in self._order:
            preview = Preview(self._order[source], started, source, machine)
            self.running[key] = max(preview, self.running.get(key, preview))

    def image(self, key: str, saved: datetime, source: str, path: Callable[[], str | None]) -> None:
        if key in self.running and saved < self.running[key].started_at:
            return
        if (image_path := path()) and saved.timestamp() > self.loaded_at.get(key, 0):
            self.loaded_at[key] = saved.timestamp()
            self.images[key] = (source, image_path)

    @property
    def ids(self) -> set[str]:
        ids = set(self.running)
        if self.images:
            ids.add(max(self.images, key=self.loaded_at.__getitem__))
        return ids

    @property
    def live_ids(self) -> set[str]:
        # One saved image must never suppress live updates from other tabs.
        return self.running.keys() - self.images.keys()

    def loaded(self, key: str, at: datetime) -> None:
        if at >= self.running[key].started_at:
            self.loaded_at[key] = at.timestamp()

    def tabs(self, displayed: DisplayedTasks, tasks: QuerySet, *, fields: Sequence[str]) -> Iterable[tuple[str, Row]]:
        # A live tab can fall outside the task window. Fetch only its label
        # and link fields, in a single query against the authorized scope.
        missing = self.ids - displayed.by_id.keys()
        if missing:
            for row in tasks.filter(pk__in=missing).values("id", "status", *fields):
                displayed.by_id[str(row["id"])] = row
        for key in sorted(self.ids):
            row = displayed.by_id.get(key)
            if row and (row["status"] == "started" or key in self.images):
                yield key, row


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


def _runner(*, cached: bool = True):
    from archivebox.crawls.base_algorithm import live_runner_machines
    from archivebox.machine.models import Machine, Process

    return runner_status(
        current_machine=Machine.current_readonly,
        processes=Process.objects.filter(process_type=Process.TypeChoices.ORCHESTRATOR, status=Process.StatusChoices.RUNNING),
        machines=live_runner_machines,
        cache_key="progress-runners" if cached else None,
    )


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
        from archivebox.workers.filesystem_background_jobs import job_queue

        # Only the visible admin monitor drives queue sampling. A background
        # heartbeat must never start a count, and collection/metrics clients
        # have no job bars to refresh. Both compact and expanded monitors
        # send poll, including the immediate poll=0 after an admin action.
        if not background and "poll" in request.GET and not getattr(request, "migration_warning", None):
            payload["filesystem_background_jobs"] = cached_counts(
                "filesystem-background-job-progress",
                lambda: job_queue.rows(live=True),
                timeout=1,
            )
        payload["server_hostname"] = os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip() or socket.gethostname()
    if not background and request.GET.get("rows"):
        payload["rows"] = _list_progress(request)
    if request.GET.get("metrics") == "1" or request.GET.get("collection") == "1":
        from archivebox.progressmonitor.collection import collection_summary

        payload["collection"] = collection_summary(request.user, refresh=not background)
    if request.GET.get("metrics") == "1":
        from archivebox.progressmonitor.metrics import progress_metrics

        payload["metrics"] = progress_metrics(request.user, system_only=background)


def _admin_audience(user):
    return "all" if user.is_superuser else f"owner-{user.pk}"


def _can_view_crawls(user):
    return user.has_perm("crawls.view_crawl") or user.has_perm("crawls.change_crawl")


def _active_snapshot_ids() -> set[str]:
    from archivebox.machine.models import Process

    # Match the same directory IDs as the expanded tree on all nodes.
    paths = (
        Process.objects.filter(
            status=Process.StatusChoices.RUNNING,
            process_type__in=(Process.TypeChoices.HOOK, Process.TypeChoices.BINARY),
        )
        .order_by()
        .values_list("pwd", flat=True)
    )
    return {
        part.replace("-", "") for path in paths if path for part in Path(path).parts if re.fullmatch("[0-9a-f]{32}", part.replace("-", ""))
    }


def has_live_progress(user) -> bool:
    """Reserve the Library's progress strip before the first poll moves its sidebar."""
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    # Use the same audience and sample as the next poll. Snapshot access alone
    # does not grant access to the parent crawl or to its queue.
    header = cache.get(f"progress-header:{_admin_audience(user)}")
    if header is not None:
        return bool(
            header.get("snapshots_active")
            or header.get("snapshots_queued")
            or (_can_view_crawls(user) and (header.get("crawls_active") or header.get("crawls_queued"))),
        )

    # Reading a single indexed match keeps both idle and queued Libraries
    # cheap. A started snapshot can outlive its final hook, so only this case
    # needs the process IDs used by the live poll.
    snapshots = scoped_records(user, Snapshot.objects.all()).order_by()
    queued = snapshots.filter(status=Snapshot.StatusChoices.QUEUED).values_list(Value(True), flat=True)
    if _can_view_crawls(user):
        crawls = scoped_records(user, Crawl.objects.filter(status__in=Crawl.RUNNABLE_STATES)).order_by()
        queued = queued.union(crawls.values_list(Value(True), flat=True), all=True)
    started = snapshots.filter(status=Snapshot.StatusChoices.STARTED)
    match = next(iter(queued.union(started.values_list(Value(False), flat=True), all=True)[:1]), None)
    if match is not False:
        return bool(match)
    # UNION ALL doesn't guarantee order. A stale started row must not mask a
    # queued snapshot or a runnable crawl if the database found it first.
    return queued.exists() or started.filter(pk__in=_active_snapshot_ids()).exists()


def _poll_summary(request, scope, snapshot, is_admin, can_view_crawls, header_key, background):
    from archivebox.core.models import Snapshot

    # An offscreen tab can read the latest header, but must never cause a count,
    # hook/process inventory, or output lookup just to keep that header warm.
    _, pid, running = _runner()

    def count_header():
        snapshots = Snapshot.objects.all()
        if not is_admin:
            snapshots = snapshots.filter(pk=snapshot.pk)
        elif not request.user.is_superuser:
            snapshots = scoped_records(request.user, snapshots)
        counts = queue_status(
            snapshots,
            queued=Snapshot.StatusChoices.QUEUED,
            started=Snapshot.StatusChoices.STARTED,
            active_ids=_active_snapshot_ids,
        )
        summary = {"snapshots_queued": counts.queued, "snapshots_active": counts.active}
        # A crawl in setup can have no snapshot processes yet. Keep Details
        # reachable without counting those snapshots as running workers.
        if is_admin and can_view_crawls:
            from archivebox.crawls.models import Crawl

            crawls = Crawl.objects.all()
            if not request.user.is_superuser:
                crawls = scoped_records(request.user, crawls)
            statuses = Crawl.status_counts(crawls, (Crawl.StatusChoices.QUEUED, Crawl.StatusChoices.STARTED))
            summary["crawls_queued"] = statuses.get(Crawl.StatusChoices.QUEUED, 0)
            summary["crawls_active"] = statuses.get(Crawl.StatusChoices.STARTED, 0)
        return summary

    header = cached_counts(header_key, count_header, background=background)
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

    Every caller, including snapshot requests, must use bounded DB reads and
    cached metadata only. Never walk, stat, open, or reconcile archive/persona
    files here, probe Supervisor, or perform network/subprocess work. Captures
    publish their state to the DB; file existence and freshness belong to the
    separate output/image request. Do not scan history or rebuild inventories
    in this one-second polling path; expensive totals belong off the request.
    """
    started = time.perf_counter()

    def detail():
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

        # A single snapshot can be open on either the admin or snapshot host.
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
        previews = Previews(preview_routes)
        navigating = set()

        def screencast_frame_url(snapshot_id: str) -> str:
            preview = previews.running.get(snapshot_id)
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

        machine_id, orchestrator_pid, orchestrator_running = _runner(cached=cache_detail)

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

        if cache_detail:
            counts = cached_counts(f"{header_key}:counts", count_header, timeout=5)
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
        expanded_crawl = request.GET.get("expanded_crawl")
        if expanded_crawl is not None:
            # A collapsed header only needs the beginning of a potentially large import.
            crawl_scope = crawl_scope.annotate(seed=Substr("urls", 1, _SEED_PREVIEW_LENGTH + 1))
        queued_scope = crawl_scope.filter(status=Crawl.StatusChoices.QUEUED)
        if expanded_crawl is not None and is_admin:
            # Submissions can create queued rows before any work starts. Check
            # the indexed status first, then look for interrupted attempts.
            children = snapshot_scope.filter(crawl_id=OuterRef("pk"))
            started_children = children.filter(status__in=[Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.SEALED])
            interrupted = children.filter(Q(downloaded_at__isnull=False) | Q(archiveresult__start_ts__isnull=False))
            queued_scope = queued_scope.annotate(
                has_started=Case(When(Exists(started_children), then=Value(True)), default=Exists(interrupted)),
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
            (Crawl.StatusChoices.QUEUED, queued_scope, crawls_queued),
        )

        def retry_deadline(row):
            # A parked queue uses a sentinel rather than a scheduled retry.
            due = row.get("retry_at")
            if is_admin and row["status"] == Crawl.StatusChoices.QUEUED and due and now < due < RETRY_AT_MAX:
                return int(due.timestamp() * 1000)
            return None

        active_crawls_list, queued_rows, hidden_crawls = job_window(
            crawl_scope,
            crawl_sections if include_tree else (),
            expanded=expanded_crawl,
            limit=max_displayed_crawls,
            fields=active_crawl_fields,
            header_fields=("id", "created_at", "created_by_id", "created_by__username", "status", "label", "schedule_id", "seed"),
            queue_fields=("has_started", "retry_at") if is_admin else (),
            hidden_url=None if crawl_id_filter or scoped_snapshot else lambda status: f"/admin/crawls/crawl/?status__exact={status}",
            count_key=f"progress-paused-crawls:{request.user.pk}:{is_admin}:{crawl_id_filter}:{scoped_snapshot.pk if scoped_snapshot else ''}",
            refresh_total=cache_detail,
        )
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
            for row in queued_rows
        ]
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
        crawl_process_pids: dict[str, int] = {}
        snapshot_process_pids: dict[str, int] = {}
        crawl_steps = ProcessSteps(machine_id)
        snapshot_steps = ProcessSteps(machine_id)
        seen_process_records: set[str] = set()
        crawls_by_id = {str(crawl["id"]): crawl for crawl in active_crawls_list}
        started_snapshot_fields = (
            "depth",
            "config__RETRY_PLUGINS",
            "config__PLUGINS",
            "created_at",
            "modified_at",
            "url",
            "timestamp",
            "bookmarked_at",
            "title",
            "downloaded_at",
            "fs_version",
            "retry_at",
        )
        queued_snapshot_fields = (
            "url",
            "title",
            "retry_at",
            # A QUEUED row whose hooks already spawned (or ?all_plugins=1) gets
            # the full payload, whose view_url needs the archive path columns.
            "fs_version",
            "timestamp",
            "bookmarked_at",
            "created_at",
        )
        snapshot_window = TaskWindow(
            snapshot_scope,
            job_field="crawl_id",
            job_ids=active_crawl_ids,
            detailed_ids=detailed_crawl_ids,
            queued_fields=queued_snapshot_fields,
            expanded=expanded_snapshot_bucket,
            limit=max_displayed_snapshots,
            # Worker directories use the compact form even when PostgreSQL casts a UUID with hyphens.
            format_id=lambda value: value.replace("-", ""),
            hidden_url=lambda key, status: f"/admin/core/snapshot/?crawl_id__exact={key}&snapshot_status={status}",
        )

        # Worker counts and screencasts cover every started crawl/snapshot, not
        # just the displayed window (and still work when the tree is skipped).
        worker_snapshot_crawls = {
            str(snapshot_id).replace("-", ""): str(crawl_id).replace("-", "")
            for snapshot_id, crawl_id in header_snapshot_scope.filter(status=Snapshot.StatusChoices.STARTED).values_list("id", "crawl_id")
        }
        worker_snapshot_crawls.update((row["id"], row["crawl_id"]) for row in snapshot_window.queued)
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
        workers = WorkerStatus()
        crawl_usage = {}
        setup_dirs = {}
        setup_runners = {}

        def process_ids(pwd, snapshot_crawls, crawl_ids):
            # The web and worker machines can mount the collection at different
            # paths. Match the innermost ID from the authorized rows.
            if not pwd:
                return "", ""
            parts = [part.replace("-", "") for part in reversed(Path(pwd).parts)]
            snapshot_id = next((part for part in parts if part in snapshot_crawls), "")
            if snapshot_id:
                return snapshot_crawls[snapshot_id], snapshot_id
            return next((part for part in parts if part in crawl_ids), ""), ""

        for proc in running_processes.iterator(chunk_size=64):
            crawl_id, snapshot_id = process_ids(proc["pwd"], worker_snapshot_crawls, worker_crawl_ids)
            if not crawl_id:
                continue
            workers.record(
                worker_id=str(proc["id"]),
                task_set_id=crawl_id,
                hostname=proc["machine__hostname"],
                task_id=snapshot_id,
                started_at=proc["started_at"],
            )
            if show_crawl_usage and crawl_id in detailed_crawl_ids and crawl_id not in crawl_usage:
                from archivebox.progressmonitor.metrics import publish_crawl_usage

                crawl_usage[crawl_id] = publish_crawl_usage.read(crawl_id, now=now, remote=proc["machine__stats__crawl_usage"]) or {}
            if not snapshot_id and crawl_id in detailed_crawl_ids and proc["process_type"] == Process.TypeChoices.HOOK:
                # The capture node's mount point can differ from the web node's.
                setup_dirs[crawl_id] = Path(proc["pwd"]).parent
                setup_runners[crawl_id] = (proc["machine_id"], proc["parent_id"])
            # The worker inventory is global for the header, even when the
            # viewer is authorized to see only one snapshot in the tree.
            if not include_tree or crawl_id not in crawls_by_id or (scoped_snapshot and snapshot_id != str(scoped_snapshot.pk)):
                continue
            _plugin, _label, phase, _hook_name = _process_label(proc["cmd"])
            if snapshot_id and proc["started_at"]:
                show_step = admin_previews and phase == "snapshot"
                # The recorder starts on about:blank. Navigation may paint
                # before its result is saved, even on a slow or failed load.
                if show_step and _plugin == "chrome" and "chrome_navigate" in _hook_name:
                    navigating.add(snapshot_id)
                previews.record(
                    snapshot_id,
                    _plugin,
                    proc["started_at"],
                    proc["machine__guid"][:8] if _plugin in preview_routes else "",
                    label=_label if show_step else None,
                )
            # Only the producing node owns this PID. Frame requests can use
            # the producer's machine directory on a shared collection.
            if proc["machine_id"] != machine_id:
                continue
            if crawl_id and proc["pid"]:
                crawl_process_pids.setdefault(crawl_id, proc["pid"])
            if phase == "snapshot" and snapshot_id and proc["pid"]:
                snapshot_process_pids.setdefault(snapshot_id, proc["pid"])

        displayed_snapshots = snapshot_window.display(
            started_snapshot_fields,
            active_ids=workers.task_ids,
            focus=focus_snapshot if focus_snapshot in previews.running else "",
            order_by="id" if expanded_crawl is not None else "-modified_at",
        )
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
            process_scope(displayed_snapshots.ids)
            .filter(machine_id=machine_id, modified_at__gte=now - timedelta(minutes=10))
            .values(*process_value_fields)
            .order_by("-modified_at")
        )

        archiveresults_by_snapshot: dict[str, list[ArchiveResult]] = {
            str(snapshot_id): [] for snapshot_id in displayed_snapshots.detail_ids
        }
        if displayed_snapshots.detail_ids:
            displayed_archiveresults = (
                archiveresult_scope.filter(snapshot_id__in=displayed_snapshots.detail_ids)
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

        displayed_snapshot_crawls = {key: row["crawl_id"] for key, row in displayed_snapshots.by_id.items()}
        chrome_ready = {}
        for proc in chain(setup_processes.iterator(chunk_size=64), recent_processes.iterator(chunk_size=64)):
            # The event catalog builds capture schemas. A server with no
            # process history should not load it just to render the admin.
            from abx_dl.events import PROCESS_EXIT_SKIPPED

            crawl_id, snapshot_id = process_ids(proc["pwd"], displayed_snapshot_crawls, crawls_by_id)
            if not crawl_id:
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
            steps = snapshot_steps if phase == "snapshot" and snapshot_id else crawl_steps
            steps.add(
                record_scope,
                proc,
                running=proc["status"] == Process.StatusChoices.RUNNING,
                status=status,
                ended_at=ended_at,
                plugin=plugin,
                label=label,
                hook_name=hook_name,
                phase=phase,
            )

        # Collection totals and per-crawl totals share one background worker
        # slot. Give an explicitly requested collection total first chance so
        # continuous crawl activity cannot keep the sidebar on a cold cache.
        telemetry = {"is_admin": is_admin}
        _add_telemetry(telemetry, request)

        # The list's provisional title, image and hook count arrive before
        # the dedicated extractors. Read only the bounded expanded cards from
        # scratch cache, never the archive or any of its output files.
        live_previews = (
            caches["thumbnails"].get_many([f"live:{key}" for key in displayed_snapshots.detail_ids])
            if displayed_snapshots.detail_ids
            else {}
        )
        badge_icons = {}
        total_workers = len(workers.worker_ids)
        # The header's "active" means captures in progress. STARTED rows also
        # include captures interrupted by a restart that wait for their crawl's
        # next turn; counting those showed e.g. 5 active while 2 were running.
        snapshots_active = len(workers.task_ids)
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
        active_by_crawl = Counter(worker_snapshot_crawls[key] for key in workers.task_ids)

        def render_crawl(crawl):
            crawl_id = str(crawl["id"])
            crawl_snapshot_counts = snapshot_window.counts.get(crawl_id, {})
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
                "hostname": workers.task_set_hosts.get(crawl_id) if is_admin else None,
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
            setup = StepProgress(crawl_steps.for_run(crawl_id, crawl["created_at"]))
            crawl_screencast_url = ""
            crawl_screencast_link = ""

            # Get active snapshots for this crawl (already prefetched)
            active_snapshots_for_crawl = []
            default_selection = parse_plugin_selection(crawl["config"].get("PLUGINS")) or get_enabled_plugins(config=crawl["config"])
            displayed = displayed_snapshots.by_job[crawl_id]
            retry_history = {}
            if is_admin and scoped_snapshot is None:
                queued_rows = [row for row in displayed if row["status"] == Snapshot.StatusChoices.QUEUED]
                if queued_rows:
                    retry_history = snapshot_retry_history(crawl, queued_rows, now)
            for snapshot in displayed:
                attempt_started_at = workers.started_at.get(snapshot["id"])
                results = StepResults(
                    archiveresults_by_snapshot.get(snapshot["id"], ()) if snapshot["status"] != Snapshot.StatusChoices.QUEUED else (),
                    key=lambda ar: (ar.plugin, ar.hook_name),
                    since=snapshot.get("downloaded_at") or snapshot.get("created_at"),
                    attempt_started_at=attempt_started_at,
                    active=(ArchiveResult.StatusChoices.QUEUED, ArchiveResult.StatusChoices.STARTED, ArchiveResult.StatusChoices.BACKOFF),
                    final=ArchiveResult.FINAL_STATES,
                )
                favicon_result, icon_path = next(get_snapshot_role_outputs(results.successful, "list_icon"), (None, None))
                screenshot_result, image_path = next(get_snapshot_role_outputs(results.successful, "primary_preview"), (None, None))

                # Share each path within this response; subsequent requests read
                # fresh rows, including partial saves that do not touch modified_at.
                # Error/no-results messages can contain dots without naming a
                # file. Only successful legacy rows may use the path fallback;
                # any status can still link files declared by the hook.
                output_paths = {
                    ar.id: ar.embed_path_db(output_file_map=ar.output_files)
                    if ar.output_files or ar.status == ArchiveResult.StatusChoices.SUCCEEDED
                    else None
                    for ar in results.latest.values()
                }
                for preview, selected in ((favicon_result, icon_path), (screenshot_result, image_path)):
                    if preview is not None and (selected or preview.id not in output_paths):
                        output_paths[preview.id] = selected or preview.embed_path_db(output_file_map=preview.output_files)

                # Report only the network code. Hook text may also contain a
                # signed destination URL, credentials or a full traceback.
                navigation_error = ""
                for result in results.latest.values():
                    if (
                        result.status == ArchiveResult.StatusChoices.FAILED
                        and result.plugin == "chrome"
                        and "chrome_navigate" in (result.hook_name or "")
                    ):
                        if match := NAVIGATION_ERROR.search(result.output_str or ""):
                            navigation_error = match[1]
                            break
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
                title_result = get_snapshot_role_result(results.current, "title_source")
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

                steps = StepProgress(expected=expected_hooks, final=("succeeded", "failed", "skipped", "noresults"))
                for ar in results.ordered(("started", "queued", "succeeded", "noresults", "failed")):
                    status = ar.status
                    process = ar.process_record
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
                    plugin_payload["source"] = "archiveresult"
                    steps.add(
                        plugin_payload,
                        started_at=ar.start_ts
                        or (process.started_at if status == ArchiveResult.StatusChoices.STARTED and process else None),
                        ended_at=ar.end_ts,
                        timeout=process.timeout if process else 120,
                        now=now,
                    )

                for proc_payload in snapshot_steps.for_run(snapshot["id"], snapshot.get("created_at")):
                    # Process commands include the executable extension, while
                    # abx-dl reports the hook's filename stem.
                    name = str(proc_payload["hook_name"])
                    plugin = proc_payload["plugin"]
                    if (
                        proc_payload["process_id"] in results.process_ids
                        or (plugin, name) in results.latest
                        or (plugin, name.rsplit(".", 1)[0]) in results.latest
                    ):
                        continue
                    steps.add(proc_payload)

                worker_state = workers.task_state(
                    str(snapshot["id"]),
                    started=snapshot["status"] == Snapshot.StatusChoices.STARTED,
                    retry_at=snapshot["retry_at"],
                    now=now,
                )
                if worker_state == "interrupted":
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
                if snapshot["status"] != Snapshot.StatusChoices.QUEUED or steps.items or snapshot_process_pids.get(str(snapshot["id"])):
                    snapshot_payload.update(
                        {
                            "view_url": snapshot_view_url(snapshot),
                            "started": attempt_started_at.isoformat() if attempt_started_at else None,
                            "progress": steps.progress,
                            "total_plugins": steps.total,
                            "completed_plugins": steps.completed,
                            "failed_plugins": steps.failed,
                            "navigation_error": navigation_error,
                            "pending_plugins": steps.pending,
                            "all_plugins": steps.items,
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
                # snapshot (or its snapshot cookie on hostile snap-* JS). Its crawl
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
            crawl_worker_state = workers.task_set_state(crawl_id, paused=is_paused)
            needs_runner = (
                request.user.is_superuser
                and crawl["status"] == Crawl.StatusChoices.STARTED
                and crawl_worker_state == "waiting"
                and not orchestrator_running
                and not workers.worker_ids
                and not retry_at_future
                and bool(started_snapshots or pending_snapshots)
                and not any(row.get("retry_at") and row["retry_at"] > now for row in displayed_snapshots.by_job[crawl_id])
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
                "setup_plugins": setup.items,
                "setup_total_plugins": setup.total,
                "setup_completed_plugins": setup.completed,
                "setup_failed_plugins": setup.failed,
                "setup_pending_plugins": setup.pending,
                "screencast_url": crawl_screencast_url,
                "screencast_link": crawl_screencast_link,
                "active_snapshots": active_snapshots_for_crawl,
                "hidden_snapshots": snapshot_window.hidden.get(crawl_id, []),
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
        if cache_detail:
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
                    previews.image(
                        str(result.snapshot_id),
                        result.end_ts,
                        result.plugin,
                        lambda result=result: (
                            result.embed_path_db(output_file_map=result.output_files) or get_plugin_default_output_path(result.plugin)
                        ),
                    )
            live_ids = previews.live_ids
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
                for row in navigations:
                    previews.loaded(str(row["snapshot_id"]), row["loaded_at"])

            if previews.ids:
                # Collapsed crawls omit card results. Fetch just the icon
                # manifests for the remaining tabs in one scoped query.
                missing_icons = previews.ids - archiveresults_by_snapshot.keys()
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
                for key, row in previews.tabs(
                    displayed_snapshots,
                    snapshot_scope,
                    fields=("crawl_id", "url", "title", "fs_version", "timestamp", "bookmarked_at", "created_at"),
                ):
                    image_url = ""
                    if key in previews.images:
                        plugin, path = previews.images[key]
                        image_url = (
                            reverse(
                                "admin:core_snapshot_preview",
                                args=(key, plugin, path.removeprefix(f"{plugin}/")),
                                query={"thumbnail": 1, "v": previews.loaded_at[key]},
                            )
                            if admin_previews
                            else snapshot_output_url(row, path) + f"?v={previews.loaded_at[key]}"
                        )
                    # Wget can publish a page cover well before Chrome's
                    # listeners attach. Fetch it on demand, never in this poll.
                    cover_url = ""
                    preview = previews.running.get(key)
                    icon_url = favicon_url(row, get_snapshot_role_result(archiveresults_by_snapshot.get(key, ()), "list_icon"))
                    if (
                        admin_previews
                        and preview
                        and preview.source == "chrome_screencast"
                        and key not in previews.loaded_at
                        and key not in navigating
                    ):
                        cover_url = reverse(
                            "admin:core_snapshot_preview",
                            args=(key,),
                            query={"after": preview.started_at.timestamp()},
                        )
                    payload["screencasts"].append(
                        {
                            "id": key,
                            "crawl_id": str(row["crawl_id"]),
                            "title": row["title"] or live_previews.get(f"live:{key}", (0, "", ""))[1],
                            "url": row["url"],
                            "favicon_url": icon_url,
                            "active": key in previews.running,
                            "status": row["status"],
                            "screencast_url": "" if image_url else screencast_frame_url(key),
                            "preview_url": image_url,
                            "cover_url": cover_url,
                            "hook": previews.latest[key][1] if key in previews.latest else "",
                            "loaded_at": previews.loaded_at.get(key),
                            "screencast_link": snapshot_view_url(row),
                        },
                    )

        if include_tree:
            add_tree()
        payload.update(telemetry)
        try:
            import ujson

            return HttpResponse(ujson.dumps(payload), content_type="application/json")
        except ImportError:
            return JsonResponse(payload)

    try:
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Process

        snapshot_id_filter = (request.GET.get("snapshot_id") or "").strip().replace("-", "")
        crawl_id_filter = (request.GET.get("crawl_id") or "").strip().replace("-", "")
        is_admin = can_view_snapshots(request)
        can_view_crawls = is_admin and _can_view_crawls(request.user)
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
        audience = _admin_audience(request.user) if is_admin else f"snapshot-{scope['snapshot_id']}"
        header_key = f"progress-header:{audience}" if request.GET.get("poll") == "1" else None
        # Delegated grants can change between polls. Cache counts but
        # re-evaluate access before returning any delegated rows.
        cache_detail = bool(header_key and (not is_admin or request.user.is_superuser))
        return progress_response(
            request,
            detail,
            summary=lambda background: _poll_summary(
                request,
                scope,
                scoped_snapshot,
                is_admin,
                can_view_crawls,
                header_key,
                background,
            ),
            audience=audience,
            scope=scope,
            cache_detail=cache_detail,
            started=started,
        )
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
