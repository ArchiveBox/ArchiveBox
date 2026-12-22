"""Cached display totals for progress polling and the public snapshot list.

Missing/stale statistics are intentional: returning useful rows and progress
quickly matters more than exact initial counts. Each viewer may poll once per
second; repeating aggregates per request would consume the small server's CPU
and hold SQLite read locks needed by the archiving runner. Callers must accept
None on a cold cache and must never wait for the refresh or count synchronously.

Background reads still take normal SQLite read locks. Existing indexes, short
batches where needed, and throttled refreshes limit their cost; moving work to
a thread does not make a scan free or require switching the database to WAL.
"""

import logging
from contextvars import copy_context
from datetime import timedelta
from threading import Lock, Thread
from time import time

from django.core.cache import cache, caches
from django.db import close_old_connections, connections
from django.db.models import Count, Exists, F, OuterRef, Q, Sum
from django.db.models.functions import Now


# This is only a process-local gate for background work, not a DB/file lock.
# Every request tries it without waiting; a busy refresh means returning the
# cached value (or None). Serializing refreshes also avoids competing scans for
# different crawls/users when many viewer tabs open at once.
_refresh_lock = Lock()


def record_rate_limits(crawl_id, deadlines, retry_at):
    """Keep the reason off the queue. A missing sample just shows Queued."""
    # Key by the batch's scheduled time so parking a large crawl never has
    # to read and rewrite all of its earlier batches. A reschedule stops
    # matching automatically. Individual domains can have later deadlines.
    key = f"rate-limits:{crawl_id}:{retry_at.timestamp() if retry_at else 0}"
    rows = {str(pk): int(due * 1000) for pk, due in deadlines.items()}
    caches["progress"].set(key, rows, timeout=max(deadlines.values()) - time())


def rate_limit_until(request, crawl_id, snapshot_id, retry_at):
    from archivebox.misc.db import uses_crawl_claims

    now = time()
    if not retry_at or retry_at.timestamp() <= now:
        if not uses_crawl_claims():
            return None
        # Shared queues leave the SQL row due for peers on other networks.
        retry_at = None
    samples = request.__dict__.setdefault("_rate_limits", {})
    key = f"rate-limits:{crawl_id}:{retry_at.timestamp() if retry_at else 0}"
    if key not in samples:
        samples[key] = caches["progress"].get(key, {})
    due = samples[key].get(str(snapshot_id))
    return due if due and due > now * 1000 else None


def crawl_summary(crawl_id, *, snapshot_id=None, completed=None):
    """Sample sealed snapshot metadata without adding table scans to polls."""
    key = f"progress-crawl:{crawl_id}:{snapshot_id or 'all'}"
    summary = cache.get(key)
    # Small crawls may end before the next 30s sample. Use the status count
    # already in the header to refresh on completion, not every viewer poll.
    # Keep the longer throttle for large result histories.
    small = completed is not None and completed <= 100
    changed = small and summary is not None and summary["snapshots"] != completed
    if (summary is None or changed or time() - summary["sampled_at"] >= 30) and _refresh_lock.acquire(blocking=False):
        if not cache.add(f"{key}:refresh", True, timeout=2 if small else 30):
            _refresh_lock.release()
            return summary

        def refresh():
            try:
                close_old_connections()
                from archivebox.core.models import ArchiveResult, Snapshot
                from archivebox.crawls.models import Crawl

                snapshots = Snapshot.objects.filter(crawl_id=crawl_id, status=Snapshot.StatusChoices.SEALED)
                if snapshot_id is not None:
                    snapshots = snapshots.filter(pk=snapshot_id)
                # Sealed results record the requests made for this snapshot,
                # including skips. Count a plugin once across all its hooks,
                # and subtract successes even if another hook failed.
                status = ArchiveResult.StatusChoices
                failed = (
                    ArchiveResult.objects.filter(snapshot_id=OuterRef("pk"))
                    .order_by()
                    .values("snapshot_id")
                    .annotate(
                        requested=Count("plugin", distinct=True),
                        bad=Count("plugin", distinct=True, filter=Q(status__in=[status.FAILED, status.NORESULTS, status.SUCCEEDED]))
                        - Count("plugin", distinct=True, filter=Q(status=status.SUCCEEDED)),
                    )
                    .filter(requested__lt=F("bad") * 2)
                )
                # Keep result grouping inside the database. Joining the hook
                # rows directly would multiply the snapshot sizes and counts.
                totals = snapshots.aggregate(
                    snapshots=Count("*"),
                    cancelled=Count("*") - Count("downloaded_at"),
                    failed=Count("downloaded_at", filter=Exists(failed)),
                    bytes=Sum("output_size", default=0),
                )
                if snapshot_id is None:
                    urls = Crawl.objects.filter(pk=crawl_id).values_list("urls", flat=True).first()
                    totals["urls_count"] = sum(1 for _, url in Crawl.iter_url_lines(urls or "") if url)
                totals["sampled_at"] = time()
                cache.set(key, totals, timeout=3600)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh crawl totals")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # The refresh belongs to the request that scheduled it, including
            # its trace and user context, even if the response finishes first.
            Thread(target=copy_context().run, args=(refresh,), name="crawl-summary", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start crawl totals refresh")
    return summary


def collection_summary(user, *, public=False, refresh=True):
    """Return cached totals immediately and, when due, start one refresh.

    Public pages need no extra AJAX/polling for these totals: an ordinary later
    page load reads the populated cache. Keep this best-effort display cache
    separate from pagination/authorization decisions, which need actual rows.
    """
    user_id = None if user.is_superuser else user.pk
    key = "progress-collection:public" if public else f"progress-collection:{'all' if user_id is None else user_id}"
    # HTTP keep-alive and load balancing do not guarantee worker affinity.
    # A process-local sample leaves another worker cold even after the count
    # has finished, making clients repeatedly receive unavailable totals.
    collection_cache = caches["progress"]
    summary = collection_cache.get(key)
    # A separate connection cannot count this transaction's uncommitted rows
    # and may block on its writes. Leave the next committed request to refresh.
    if not refresh or connections["default"].in_atomic_block:
        return summary
    # Even indexed COUNT/SUM aggregates scan the index. Never make HTTP wait for
    # that scan on a large collection. Serve stale totals while one worker refreshes;
    # a single non-blocking lock prevents a queue of scans from concurrent clients.
    if (summary is None or time() - summary["sampled_at"] >= 60) and _refresh_lock.acquire(blocking=False):
        # Throttle failures too: a broken/locked database must not trigger work
        # and log output on every sidebar poll, including on another worker.
        try:
            refresh_due = collection_cache.add(f"{key}:refresh", True, timeout=60)
        except Exception:
            # A disk-cache error must not retain the shared statistics slot.
            _refresh_lock.release()
            raise
        if not refresh_due:
            _refresh_lock.release()
            return summary

        def refresh():
            try:
                close_old_connections()
                from archivebox.core.models import Snapshot

                snapshots = Snapshot.objects.all()
                if public:
                    from archivebox.core.permissions import PERMISSIONS_PUBLIC

                    # SQLite can choose a table scan for equality after ANALYZE
                    # on an all-public archive. Equal range bounds keep the count
                    # on the existing permissions index. It is still O(n), so
                    # public pages share this background cache, never await it.
                    # Count the indexed, non-null permissions column so this
                    # needs no Snapshot table reads or new covering-index migration.
                    totals = snapshots.filter(permissions__gte=PERMISSIONS_PUBLIC, permissions__lte=PERMISSIONS_PUBLIC).aggregate(
                        snapshots=Count("permissions"),
                    )
                else:
                    if user_id is not None:
                        snapshots = snapshots.filter(crawl__created_by_id=user_id)
                    # COUNT(*) + SUM(output_size) can use Snapshot's covering size index.
                    # Snapshot.output_size is maintained when ArchiveResult sizes change.
                    totals = snapshots.aggregate(snapshots=Count("*"), bytes=Sum("output_size"))
                    if user_id is None:
                        from archivebox.machine.models import Machine, Process

                        # Replaced containers can leave RUNNING rows forever.
                        # Count new servers immediately, then use the runner's
                        # existing heartbeat even when it has no crawls to run.
                        servers = Process.objects.filter(
                            machine_id=OuterRef("pk"),
                            status=Process.StatusChoices.RUNNING,
                            process_type__in=(Process.TypeChoices.SERVER, Process.TypeChoices.ORCHESTRATOR),
                            modified_at__gte=Now() - timedelta(minutes=5),
                        )
                        nodes = Machine.objects.filter(Exists(servers))
                        totals["nodes"] = {
                            (stats or {}).get("node") or host: (stats or {}).get("archivebox_version")
                            for host, stats in nodes.values_list("hostname", "stats")
                        }
                        # The existing collection refresh can count current
                        # layouts from the fs_version index. A filtered SUM
                        # here would instead read the whole snapshot table.
                        target = Snapshot._fs_current_version()
                        layouts = snapshots.order_by("fs_version").values_list("fs_version", flat=True)
                        oldest = layouts.first()
                        if oldest and oldest < target:
                            done = snapshots.filter(fs_version=target).count()
                            previous = (summary or {}).get("migration")
                            now = time()
                            sample = dict(done=done, total=totals["snapshots"], size=totals["bytes"] or 0, at=now, started=now)
                            sample["layouts"] = "–".join(dict.fromkeys((oldest, layouts.last() or oldest)))
                            if previous:
                                # New captures already have the latest layout. Only
                                # count upgrades when the old backlog shrinks too.
                                advanced = done - previous["done"]
                                moved = min(advanced, advanced + previous["total"] - sample["total"])
                                if moved > 0:
                                    sample["started"] = previous["started"]
                                    sample["rate"] = moved / max(1, now - previous["at"])
                            # The initial HTML and the next live progress response
                            # must use the same sample, even on a cold page load.
                            totals["migration"] = sample
                        elif not oldest or oldest == target == layouts.last():
                            # Only a fresh collection sample can confirm completion.
                            totals["migration"] = None
                totals["bytes"] = totals.get("bytes") or 0
                totals["sampled_at"] = time()
                # Retain old totals longer than the 60s refresh interval so a
                # slow/failed refresh does not force every tab back to a cold
                # count. Staleness is acceptable; blocking page loads is not.
                collection_cache.set(key, totals, timeout=3600)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh collection totals")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # Plain threads otherwise drop the initiating request's context.
            Thread(target=copy_context().run, args=(refresh,), name="collection-summary", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start collection totals refresh")
    return summary


def snapshot_list_count(queryset, *, first_match=False, refresh=True):
    """Debounced display count or public-sidebar witness; never an action scope."""
    from hashlib import sha256
    from django.core.exceptions import EmptyResultSet
    from django.db import connections

    queryset = queryset.order_by().prefetch_related(None).select_related(None)
    try:
        sql, params = queryset.query.sql_with_params()
    except EmptyResultSet:
        return {"count": 0, "snapshot_id": None, "sampled_at": time()}
    key = "snapshot-list-count:" + sha256(repr((queryset.db, sql, params, first_match)).encode()).hexdigest()
    summary = cache.get(key)
    # Uncommitted test/admin transactions must not launch another connection
    # that waits on their writes or counts a different version of those rows.
    if not refresh or connections[queryset.db].in_atomic_block:
        return summary
    if (summary is None or time() - summary["sampled_at"] >= 60) and _refresh_lock.acquire(blocking=False):
        if not cache.add(f"{key}:refresh", True, timeout=60):
            _refresh_lock.release()
            return summary

        def refresh():
            try:
                close_old_connections()
                # Let the database count/filter its index. Walking every PK in
                # Python made each refresh hydrate the entire collection, even
                # for an empty indexed folder, and contend with HTTP for the GIL.
                # A witness needs at most one row; a count returns only a scalar.
                snapshot_id = next(iter(queryset.values_list("pk", flat=True)[:1]), None) if first_match else None
                count = 0 if first_match else queryset.count()
                snapshot_id = str(snapshot_id) if snapshot_id is not None else None
                cache.set(key, {"count": count, "snapshot_id": snapshot_id, "sampled_at": time()}, timeout=3600)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh snapshot list count")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # Attribute this count to its requesting page, not an orphan SQL span.
            Thread(target=copy_context().run, args=(refresh,), name="snapshot-list-count", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start snapshot list count refresh")
    return summary
