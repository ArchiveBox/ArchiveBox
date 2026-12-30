"""Infrequent, read-only telemetry. Polls return cached data without waiting."""

import asyncio
import json
import logging
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic, time

import psutil
from atomicwrites import atomic_write
from django.core.cache import cache, caches
from django.db import close_old_connections, connections
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.utils import timezone

from archivebox.config.constants import CONSTANTS
from django_machine_process.detect import LOW_DISK_THRESHOLD_GB, cpu_load_percent, get_live_system_stats
from archivebox.progressmonitor.collection import failed_load_count, refresh_context
from archivebox.workers.resource_admission import resource_admission

_refresh_lock = Lock()
REFRESH_SECONDS = 60
live_crawl_usage = {}
crawl_usage_ready = Event()


def _hook_usage(hooks):
    # Walk the runner once per sample, not once per hook. Chrome renderers
    # are descendants of its launch hook, while sibling crawls share only
    # the Python parent. Never charge that parent to every crawl.
    children = defaultdict(list)
    runner = psutil.Process()
    for process in runner.children(recursive=True):
        try:
            children[process.ppid()].append(process)
        except (psutil.Error, OSError):
            continue
    roots = {hook.pid for hook in hooks if hook.returncode is None}
    pending = [process for process in children[runner.pid] if process.pid in roots]
    ram = 0
    cpu = {}
    while pending:
        process = pending.pop()
        pending.extend(children[process.pid])
        try:
            with process.oneshot():
                times = process.cpu_times()
                ram += process.memory_info().rss
                # psutil identities include creation time, so PID reuse cannot
                # turn an old hook's accumulated CPU time into a new reading.
                cpu[process] = times.user + times.system
        except (psutil.Error, OSError):
            continue
    # The web UI may be on another machine. Read quotas on the runner in
    # this same background sample so changing a container limit takes effect.
    return ram, cpu, resource_admission.cpu_capacity()


async def publish_crawl_usage(crawl_id, running_hooks, config):
    """Sample on the capturing node, independently of viewers and polling."""
    key = f"live:crawl:{crawl_id}"
    previous = {}
    first_sample = True
    last = monotonic()
    try:
        # The capturing node may override frozen limits via its own environment.
        limits = {name: config[name] for name in ("CRAWL_MAX_URLS", "CRAWL_MAX_SIZE", "CRAWL_TIMEOUT", "SNAPSHOT_MAX_SIZE")}
        while True:
            await asyncio.sleep(3 if previous else 1)
            hooks = tuple(running_hooks.values())
            ram, cpu, capacity = await asyncio.to_thread(_hook_usage, hooks) if hooks else (0, {}, None)
            now = monotonic()
            if cpu and capacity:
                # The sampler starts before the crawl emits its first hook.
                # New processes contribute all CPU time up to this sample.
                used = sum(max(0, seconds - previous.get(process, 0)) for process, seconds in cpu.items())
                sample = {
                    "sampled_at": time(),
                    "limits": limits,
                    "ram_bytes": ram,
                    "cpu_percent": cpu_load_percent(used / (now - last), capacity),
                }
                live_crawl_usage[crawl_id] = sample
                if first_sample:
                    # Short crawls can finish before the runner's first 10s
                    # heartbeat. Publish once at startup for remote viewers.
                    from archivebox.misc.db import uses_crawl_claims

                    if uses_crawl_claims():
                        crawl_usage_ready.set()
                    first_sample = False
                # Share the same short-lived scratch space as live previews.
                await asyncio.to_thread(caches["thumbnails"].set, key, sample, timeout=10)
            else:
                live_crawl_usage.pop(crawl_id, None)
            previous, last = cpu, now
    except Exception:
        logging.getLogger(__name__).exception("Could not sample crawl resource usage")
    finally:
        live_crawl_usage.pop(crawl_id, None)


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
    warnings = Counter()
    rows = []
    for pk, hostname, stats in nodes:
        stats = stats if isinstance(stats, dict) else {}
        issues = {}
        row = {"hostname": hostname, "urls": rates.get(pk, 0), "warnings": issues}
        rows.append(row)
        sampled = stats.get("sampled_at")
        if not isinstance(sampled, (int, float)) or sampled < since.timestamp():
            row["status"] = "stale stats" if sampled else "no stats"
            warnings[row["status"]] += 1
            continue

        # Check each resource independently; one node can be short of both
        # RAM and disk. Older peers may lack pressure or container quotas.
        pressure = stats.get("pressure_percent")
        ram = pressure.get("memory") if isinstance(pressure, dict) else None
        if isinstance(ram, (int, float)):
            row["ram"] = ram
            if ram > 90:
                issues["ram"] = "high memory pressure"
        load = stats.get("cpu_load")
        cores = stats.get("cpu_capacity") or stats.get("cpu_count")
        if isinstance(load, (list, tuple)) and len(load) >= 3 and isinstance(load[2], (int, float)) and isinstance(cores, (int, float)):
            row.update(load=load[2], cores=cores)
            if machine_health_warning({"cpu_load": load, "cpu_count": cores})["mode"]:
                issues["cpu"] = "high load"
        # Data and scratch can be separate mounts. Report the bottleneck
        # in free bytes and use that same drive's utilization for warnings.
        disks = [(free, name) for name in ("data", "tmp") if isinstance(free := stats.get(f"disk_{name}_free_gb"), (int, float))]
        if disks:
            free, name = min(disks)
            row["disk"] = free
            used = stats.get(f"disk_{name}_used_pct")
            if free < LOW_DISK_THRESHOLD_GB or (isinstance(used, (int, float)) and used > 90):
                issues["disk"] = "low disk"
        if not any(key in row for key in ("load", "ram", "disk")):
            row["status"] = "no stats"
            warnings["no stats"] += 1
        warnings.update(issues.values())
    healthy = sum(not row["warnings"] and not row.get("status") for row in rows)
    prefix = f"{healthy}/" if warnings else ""
    label = f"{prefix}{len(nodes)} nodes healthy" + "".join(f" | {count} {reason}" for reason, count in warnings.items())
    # Missing readings belong in the summary but do not indicate resource pressure.
    return {"count": len(nodes), "healthy": healthy, "label": label, "rows": rows, "warning": any(row["warnings"] for row in rows)}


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
