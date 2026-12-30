"""Infrequent, read-only telemetry. Polls return cached data without waiting."""

import json
import logging
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from time import time

from atomicwrites import atomic_write
from django.core.cache import cache, caches
from django.db import close_old_connections, connections
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.utils import timezone

from django_live_progress.metrics import node_health
from django_machine_process.detect import LOW_DISK_THRESHOLD_GB, get_live_system_stats
from django_model_workers.live import ResourceSample, ResourceUsage

from archivebox.config.constants import CONSTANTS
from archivebox.misc.db import uses_crawl_claims
from archivebox.progressmonitor.collection import failed_load_count, refresh_context
from archivebox.workers.resource_admission import resource_admission

_refresh_lock = Lock()
REFRESH_SECONDS = 60
live_crawl_usage: dict[str, ResourceSample] = {}
crawl_usage_ready = Event()
publish_crawl_usage = ResourceUsage(
    cpu_capacity=resource_admission.cpu_capacity,
    cache="thumbnails",
    prefix="live:crawl",
    samples=live_crawl_usage,
    limits=("CRAWL_MAX_URLS", "CRAWL_MAX_SIZE", "CRAWL_TIMEOUT", "SNAPSHOT_MAX_SIZE"),
    ready=crawl_usage_ready,
    shared=uses_crawl_claims,
    logger=logging.getLogger(__name__),
    error_message="Could not sample crawl resource usage",
)


def recent_nodes(now, successful, content):
    from archivebox.core.templatetags.core_tags import machine_health_warning
    from archivebox.crawls.base_algorithm import live_runner_machines
    from archivebox.machine.models import Machine, Process

    # Keep idle runners visible and include short-lived captures between polls.
    since = now - timedelta(minutes=5)
    work = Process.objects.filter(created_at__range=(since, now), process_type__in=[Process.TypeChoices.HOOK, Process.TypeChoices.BINARY])
    machines = live_runner_machines() | Machine.objects.filter(pk__in=work.values("machine_id"))
    nodes = list(machines.order_by("hostname", "pk").values_list("pk", "hostname", "stats"))
    if len(nodes) < 2:
        return None
    # Attribute each saved snapshot to its latest successful web output.
    # A retry on another node or several HTML plugins must not multiply it.
    # Group the same indexed hour as the badge, once for the entire cluster.
    capture = content.filter(process_id__isnull=False).order_by("-end_ts", "-pk").values("process__machine_id")[:1]
    rates = dict(
        successful.order_by()
        .annotate(node_id=Subquery(capture, output_field=Machine._meta.pk))
        .values_list("node_id")
        .annotate(urls=Count("url", distinct=True)),
    )
    return node_health(nodes, rates, since, health_warning=machine_health_warning, low_disk_gb=LOW_DISK_THRESHOLD_GB, unit="urls")


def system_metrics_path():
    """Local sampler output shared with collection-side tools."""
    from archivebox.config.common import get_config

    return Path(get_config(resolve_plugins=False).TMP_DIR) / "progress-system-metrics.json"


def progress_metrics(user, *, crawl_id=None, snapshot_id=None, system_only=False):
    """Keep authorization scope in the cache key; never disclose host stats to guests."""
    if not (user.is_active and user.is_staff) or (system_only and not user.is_superuser):
        return None
    owner_id = None if user.is_superuser else user.pk
    key = f"progress-metrics:{owner_id}:{crawl_id}:{snapshot_id}"
    try:
        summary = cache.get(key)
        # A background tab can keep the inexpensive OS gauges fresh without
        # starting throughput queries (or one sampler per owner).
        sample = cache.get("progress-system-metrics") if system_only else summary
        if system_only and sample:
            summary = {**(summary or {}), "system": sample}
    except Exception:
        # Optional telemetry must not break capture progress when its cache fails.
        return None
    if (sample is None or time() - sample["sampled_at"] >= REFRESH_SECONDS) and _refresh_lock.acquire(blocking=False):
        try:
            refresh_key = "progress-system-metrics" if system_only else key
            refresh_due = cache.add(f"{refresh_key}:refresh", True, timeout=REFRESH_SECONDS)
        except Exception:
            refresh_due = False
        if not refresh_due:
            _refresh_lock.release()
            return summary

        def refresh():
            try:
                close_old_connections()
                from archivebox.core.models import ArchiveResult, Snapshot

                throughput = nodes = None
                if not system_only:
                    from archivebox.plugins.discovery import get_archive_result_names, get_plugin_catalog

                    now = timezone.now()
                    # Existing downloaded_at index bounds this to one hour, not the
                    # archive's lifetime. Finish SQL before any OS/filesystem work.
                    scope = Snapshot.objects.filter(
                        status=Snapshot.StatusChoices.SEALED,
                        downloaded_at__gte=now - timedelta(hours=1),
                        downloaded_at__lte=now,
                    )
                    if owner_id is not None:
                        from archivebox.core.permissions import scoped_records

                        scope = scoped_records(user, scope)
                    if crawl_id:
                        scope = scope.filter(crawl_id=crawl_id)
                    if snapshot_id:
                        scope = scope.filter(pk=snapshot_id)
                    # Sealing advances the queue even for failed loads. Require a
                    # saved Web output and reject Chrome error pages, including
                    # navigations that started before the rolling hour. A wget-only
                    # capture can succeed without launching a browser.
                    results = ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))
                    navigation = results.filter(plugin="chrome", hook_name__contains="chrome_navigate")
                    succeeded = ArchiveResult.StatusChoices.SUCCEEDED
                    web = [
                        name
                        for plugin in get_plugin_catalog().values()
                        if plugin.manifest.get("snapshot_output_group") == "html"
                        for name in get_archive_result_names(plugin.name)
                    ]
                    content = results.filter(plugin__in=web, status=succeeded, output_size__gt=0)
                    captured = Exists(content) & ~Exists(navigation.exclude(status=succeeded))
                    throughput = scope.aggregate(
                        successful=Count("url", distinct=True, filter=captured),
                        navigation_failures=failed_load_count(),
                        last_hour=Count("downloaded_at"),
                        last_30_minutes=Count("downloaded_at", filter=Q(downloaded_at__gte=now - timedelta(minutes=30))),
                    )
                    if not throughput["navigation_failures"]:
                        del throughput["navigation_failures"]
                    nodes = recent_nodes(now, scope.filter(captured), content) if owner_id is None else None
                # Successive refreshes can land on different HTTP workers.
                # Share the baseline on local scratch only in this background
                # sampler. Polls still use each worker's in-memory cache.
                system = caches["progress"].get("progress-system-metrics") if owner_id is None else None
                if owner_id is None and (system is None or time() - system["sampled_at"] >= REFRESH_SECONDS):
                    system = get_live_system_stats(CONSTANTS.DATA_DIR, subdir="archive", previous=system)
                    caches["progress"].set("progress-system-metrics", system, timeout=3600)
                    # Publish once per sample; readers never start another sampler.
                    # Failure of this optional handoff must not hide UI metrics.
                    try:
                        filename = system_metrics_path()
                        filename.parent.mkdir(parents=True, exist_ok=True)
                        with atomic_write(filename, overwrite=True) as stream:
                            json.dump(system, stream)
                    except OSError:
                        logging.getLogger(__name__).warning("Could not publish system metrics", exc_info=True)
                if system is not None:
                    cache.set("progress-system-metrics", system, timeout=3600)
                if system_only:
                    return
                cache.set(
                    key,
                    {"sampled_at": time(), "throughput": throughput, "system": system, "nodes": nodes},
                    timeout=3600,
                )
            except Exception:
                logging.getLogger(__name__).exception("Could not sample progress metrics")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # Keep the polling request's context on its deferred database work.
            Thread(target=refresh_context().run, args=(refresh,), name="progress-metrics", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start progress metrics sampler")
    return summary
