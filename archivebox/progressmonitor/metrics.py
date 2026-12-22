"""Infrequent, read-only telemetry. Polls return cached data without waiting."""

import json
import logging
from collections import Counter
from contextvars import copy_context
from datetime import timedelta
from pathlib import Path
from threading import Lock, Thread
from time import time

from atomicwrites import atomic_write
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from archivebox.config.constants import CONSTANTS
from archivebox.machine.detect import get_live_system_stats

_refresh_lock = Lock()
REFRESH_SECONDS = 60


def recent_nodes(now):
    from archivebox.core.templatetags.core_tags import machine_health_warning
    from archivebox.machine.models import Machine, Process

    # Count each machine once, including short-lived hooks between polls.
    since = now - timedelta(minutes=5)
    work = Process.objects.filter(created_at__range=(since, now), process_type__in=[Process.TypeChoices.HOOK, Process.TypeChoices.BINARY])
    nodes = list(Machine.objects.filter(pk__in=work.values("machine_id")).order_by("hostname").values_list("hostname", "stats"))
    if len(nodes) < 2:
        return None
    warnings = Counter()
    lines = ["Capture activity in the last 5 minutes"]
    for hostname, stats in nodes:
        stats = stats if isinstance(stats, dict) else {}
        name = f"{stats['node']} ({hostname})" if stats.get("node") else hostname
        try:
            if stats["sampled_at"] < since.timestamp():
                warnings["stale stats"] += 1
                lines.append(f"{name} · stale stats")
                continue
            load = stats["cpu_load"][2]
            readings = (
                f"15m load {load:.1f} / {stats['cpu_count']} CPUs · "
                f"RAM {stats['mem_virt_used_pct']:.0f}% · {stats['disk_data_free_gb']:.2f} GiB free"
            )
            warning = machine_health_warning(stats)["mode"].replace("_", " ")
        except (KeyError, TypeError, ValueError, IndexError):
            warning, readings = "no stats", ""
        if warning:
            warnings[warning] += 1
        lines.append(f"{name} · {warning or 'healthy'} · {readings}".rstrip(" ·"))
    prefix = f"{len(nodes) - sum(warnings.values())}/" if warnings else ""
    label = f"{prefix}{len(nodes)} nodes healthy" + "".join(f" | {count} {reason}" for reason, count in warnings.items())
    return {"label": label, "title": "\n".join(lines), "warning": bool(warnings)}


def system_metrics_path():
    """Local sampler output shared with collection-side tools."""
    from archivebox.config.common import get_config

    return Path(get_config(resolve_plugins=False).TMP_DIR) / "progress-system-metrics.json"


def progress_metrics(user, *, crawl_id=None, snapshot_id=None, system_only=False):
    """Keep authorization scope in the cache key; never disclose host stats to guests."""
    if not (user.is_staff or user.is_superuser):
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

                if not system_only:
                    now = timezone.now()
                    # Existing downloaded_at index bounds this to one hour, not the
                    # archive's lifetime. Finish SQL before any OS/filesystem work.
                    scope = Snapshot.objects.filter(downloaded_at__gte=now - timedelta(hours=1), downloaded_at__lte=now)
                    if owner_id is not None:
                        scope = scope.filter(crawl__created_by_id=owner_id)
                    if crawl_id:
                        scope = scope.filter(crawl_id=crawl_id)
                    if snapshot_id:
                        scope = scope.filter(pk=snapshot_id)
                    # One rejected navigation may fail many dependent hooks.
                    # Count it once against this hour's snapshots. Keep the
                    # check in the background sample, never the polling path.
                    failed_load = ArchiveResult.objects.filter(
                        snapshot_id=OuterRef("pk"),
                        plugin="chrome",
                        hook_name__contains="chrome_navigate",
                        status=ArchiveResult.StatusChoices.FAILED,
                        end_ts__gte=now - timedelta(hours=1),
                    )
                    throughput = scope.aggregate(
                        navigation_failures=Count("downloaded_at", filter=Exists(failed_load)),
                        last_hour=Count("downloaded_at"),
                        last_30_minutes=Count("downloaded_at", filter=Q(downloaded_at__gte=now - timedelta(minutes=30))),
                    )
                    if not throughput["navigation_failures"]:
                        del throughput["navigation_failures"]
                    nodes = recent_nodes(now) if owner_id is None else None
                system = cache.get("progress-system-metrics")
                if system is None or time() - system["sampled_at"] >= REFRESH_SECONDS:
                    system = get_live_system_stats(CONSTANTS.DATA_DIR)
                    cache.set("progress-system-metrics", system, timeout=3600)
                    # Publish once per sample; readers never start another sampler.
                    # Failure of this optional handoff must not hide UI metrics.
                    try:
                        filename = system_metrics_path()
                        filename.parent.mkdir(parents=True, exist_ok=True)
                        with atomic_write(filename, overwrite=True) as stream:
                            json.dump(system, stream)
                    except OSError:
                        logging.getLogger(__name__).warning("Could not publish system metrics", exc_info=True)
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
            Thread(target=copy_context().run, args=(refresh,), name="progress-metrics", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start progress metrics sampler")
    return summary
