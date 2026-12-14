"""Infrequent, read-only telemetry. Polls return cached data without waiting."""

import json
import logging
from contextvars import copy_context
from datetime import timedelta
from pathlib import Path
from threading import Lock, Thread
from time import time

from atomicwrites import atomic_write
from django.core.cache import caches
from django.db import close_old_connections, connections
from django.db.models import Count, Q
from django.utils import timezone

from archivebox.config.constants import CONSTANTS
from archivebox.machine.detect import get_live_system_stats

_refresh_lock = Lock()
REFRESH_SECONDS = 60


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
    metrics_cache = caches["progress"]
    try:
        summary = metrics_cache.get(key)
        # A background tab can keep the inexpensive OS gauges fresh without
        # starting throughput queries (or one sampler per owner).
        system = metrics_cache.get("progress-system-metrics")
        sample = system if system_only else summary
        if system and (summary or system_only):
            # A different worker can have sampled the host more recently than
            # this view's throughput was counted.
            summary = {**(summary or {}), "system": {key: value for key, value in system.items() if key != "io_counters"}}
    except Exception:
        # Optional telemetry must not break capture progress when its cache fails.
        return None
    if (sample is None or time() - sample["sampled_at"] >= REFRESH_SECONDS) and _refresh_lock.acquire(blocking=False):
        try:
            refresh_key = "progress-system-metrics" if system_only else key
            refresh_due = metrics_cache.add(f"{refresh_key}:refresh", True, timeout=REFRESH_SECONDS)
        except Exception:
            refresh_due = False
        if not refresh_due:
            _refresh_lock.release()
            return summary

        def refresh():
            try:
                close_old_connections()
                from archivebox.core.models import Snapshot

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
                    throughput = scope.aggregate(
                        last_hour=Count("downloaded_at"),
                        last_30_minutes=Count("downloaded_at", filter=Q(downloaded_at__gte=now - timedelta(minutes=30))),
                    )
                system = metrics_cache.get("progress-system-metrics")
                if system is None or time() - system["sampled_at"] >= REFRESH_SECONDS:
                    # Disk counters are host-wide. The next sampler may run in a
                    # different HTTP worker, so keep the baseline with the sample.
                    system = get_live_system_stats(CONSTANTS.DATA_DIR, previous_io=(system or {}).get("io_counters"))
                    metrics_cache.set("progress-system-metrics", system, timeout=3600)
                    # Publish once per sample; readers never start another sampler.
                    # Failure of this optional handoff must not hide UI metrics.
                    try:
                        filename = system_metrics_path()
                        filename.parent.mkdir(parents=True, exist_ok=True)
                        with atomic_write(filename, overwrite=True) as stream:
                            json.dump({key: value for key, value in system.items() if key != "io_counters"}, stream)
                    except OSError:
                        logging.getLogger(__name__).warning("Could not publish system metrics", exc_info=True)
                if system_only:
                    return
                metrics_cache.set(
                    key,
                    {"sampled_at": time(), "throughput": throughput},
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
