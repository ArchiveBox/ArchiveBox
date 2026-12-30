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
import re
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http import HTTPStatus
from threading import Lock, Thread
from time import time

from django.conf import settings
from django.core.cache import cache, caches
from django.db import DatabaseError, close_old_connections, connections
from django_abx_search.pagination.db import preview_query_budget, preview_timed_out
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q, RowRange, Subquery, Sum, Window
from django.db.models.functions import Coalesce, Greatest, Now, Substr
from django.utils import timezone


# This is only a process-local gate for background work, not a DB/file lock.
# Every request tries it without waiting; a busy refresh means returning the
# cached value (or None). Serializing refreshes also avoids competing scans for
# different crawls/users when many viewer tabs open at once.
_refresh_lock = Lock()


def refresh_context():
    # copy_context() shares mutable values. The debug SQL tracker remembers
    # the last connection opened, so sharing it would leave the request
    # formatting its next query on the refresh thread's closed connection.
    # Isolate only that tracker and keep the request's user and trace context.
    if settings.DEBUG_REQUESTS_TRACKER:
        from requests_tracker.sql.sql_tracker import SQLTracker

        with SQLTracker():
            return copy_context()
    return copy_context()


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


# Hook output can contain signed URLs or credentials. Share the same
# allowlist for the live error and the later retry explanation.
NAVIGATION_ERROR = re.compile(r"\b(?:net::)?(ERR_[A-Z0-9_]+|HTTP [45]\d\d)\b")


def snapshot_retry_history(crawl, queued, now):
    """Map each waiting URL to its own failed attempts, never a sibling's."""
    from archivebox.core.models import ArchiveResult, Snapshot, SnapshotTag

    # Retry-After keeps the snapshot ID. A matching timestamp alone doesn't
    # identify a failure, since domain limits can park many siblings together.
    waiting = {row["id"]: row["retry_at"] for row in queued if row["retry_at"] and row["retry_at"] > now}
    seed = None
    if "retry" in (crawl["tags_str"] or "").split(","):
        # The automatic rule starts a new crawl for exactly the source URL.
        seed = next((row for row in queued if row["url"] == crawl["urls"]), None)
    if not waiting and not seed:
        return {}

    # Keep polling cheap on long waits. Changing the set of URLs or their
    # deadlines invalidates the cached reasons without waiting for expiry.
    scope = (crawl["created_by_id"], crawl["persona_id"], seed["id"] if seed else None)
    key = "retry-history:" + sha256(repr((scope, waiting)).encode()).hexdigest()
    if (cached := caches["progress"].get(key)) is not None:
        return cached

    ids = []
    tags = {}
    if seed:
        # The default rule makes a new crawl, without a parent FK. Follow its
        # owner/persona scope and both markers. Stop at a gap rather than
        # attributing a separate capture of the same URL to this retry.
        prior = list(
            Snapshot.objects.filter(
                url=seed["url"],
                crawl__created_by_id=crawl["created_by_id"],
                crawl__persona_id=crawl["persona_id"],
                created_at__lt=seed["created_at"],
            )
            .order_by("-created_at", "-pk")
            .values_list("pk", "created_at")[:8],
        )
        candidates = [seed["id"], *(pk for pk, _ in prior)]
        for pk, name in SnapshotTag.objects.filter(snapshot_id__in=candidates).values_list("snapshot_id", "tag__name"):
            tags.setdefault(str(pk), set()).add(name.casefold())

        def attempt(pk):
            return max((int(tag[8:]) for tag in tags.get(str(pk), ()) if re.fullmatch(r"retries=[0-9]+", tag)), default=0)

        count = attempt(seed["id"])
        created = seed["created_at"]
        for pk, earlier in prior:
            if attempt(pk) != count - 1 or f"retried={timezone.localdate(created)}" not in tags.get(str(pk), ()):
                break
            count -= 1
            if not ids or not count:
                ids.append(str(pk))
            created = earlier
            if not count:
                break

    # One query for the displayed queue, including Retry-After received
    # by another worker. Only failed navigations carry this retry deadline.
    failed = ArchiveResult.objects.filter(status=ArchiveResult.StatusChoices.FAILED).filter(
        Q(snapshot_id__in=ids)
        | Q(snapshot_id__in=waiting.keys(), retry_at=F("snapshot__retry_at"), plugin="chrome", hook_name__contains="chrome_navigate"),
    )
    errors = {}
    plugins = {}
    for pk, plugin, hook, message, status in (
        failed.annotate(message=Substr("output_str", 1, 256))
        .order_by("created_at")
        .values_list(
            "snapshot_id",
            "plugin",
            "hook_name",
            "message",
            "output_json__status",
        )
    ):
        pk = str(pk)
        plugins.setdefault(pk, set()).add(plugin)
        if plugin == "chrome" and "chrome_navigate" in (hook or ""):
            match = NAVIGATION_ERROR.search(message or "")
            if re.fullmatch(r"[45]\d\d", str(status)):
                errors[pk] = f"HTTP {status}"
            elif match:
                errors[pk] = match[1]

    history = {}
    for pk in [*waiting, *ids]:
        if pk not in plugins and pk not in ids:
            continue
        names = sorted(plugins.get(pk, ()))
        reason = errors.get(pk)
        if reason and reason.startswith("HTTP "):
            try:
                reason += " " + HTTPStatus(int(reason[5:])).phrase
            except ValueError:
                pass  # Keep non-standard HTTP codes even when they have no phrase.
        if not reason and "stalled" in tags.get(pk, ()):
            reason = "Capture stalled"
        if not reason and names:
            reason = "Failed plugins · " + ", ".join(names[:5])
            if len(names) > 5:
                reason += f" +{len(names) - 5}"
        if seed and pk in ids:
            history.setdefault(seed["id"], []).append({"id": pk, "reason": reason or ""})
        elif reason:
            history[pk] = [{"id": pk, "reason": reason}]
    if seed and len(history.get(seed["id"], ())) > 2:
        # A retry can itself receive Retry-After. Keep the latest and the original.
        history[seed["id"]].pop(1)
    caches["progress"].set(key, history, timeout=60)
    return history


def failed_load_count():
    # A page can have dozens of inapplicable extractors, and a failed load
    # can produce many dependent errors. Count its navigation failure once.
    from archivebox.core.models import ArchiveResult, Snapshot

    failed = ArchiveResult.objects.filter(
        snapshot_id=OuterRef("pk"),
        plugin="chrome",
        hook_name__contains="chrome_navigate",
        status=ArchiveResult.StatusChoices.FAILED,
    )
    return Count("downloaded_at", filter=Q(Exists(failed), status=Snapshot.StatusChoices.SEALED))


def capture_times(crawl_id, snapshot_id, sampled_at):
    """Active seconds for the crawl and the average per completed URL."""
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process

    completed = Q(snapshot__status=Snapshot.StatusChoices.SEALED)
    # Missing download times indicate cancellation on sealed rows. Later
    # hooks such as indexing don't belong to the original capture.
    captured = completed & Q(start_ts__lt=F("snapshot__downloaded_at"))
    unfinished = Q(snapshot__status__in=[Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.PAUSED])
    finished_hook = Q(status__in=ArchiveResult.FINAL_STATES, end_ts__gt=F("start_ts"))
    # A STARTED row alone can outlive its worker after an interruption.
    running_hook = Q(
        Exists(Process.objects.filter(pk=OuterRef("process_id"), status=Process.StatusChoices.RUNNING)),
        snapshot__status=Snapshot.StatusChoices.STARTED,
        status=ArchiveResult.StatusChoices.STARTED,
        end_ts__isnull=True,
        start_ts__lt=sampled_at,
    )
    results = ArchiveResult.objects.filter(
        ((captured | unfinished) & finished_hook) | running_hook,
        snapshot__crawl_id=crawl_id,
    )
    if snapshot_id is not None:
        results = results.filter(snapshot_id=snapshot_id)

    # Count each second once across all hooks for Active, and once per URL
    # for AVG. A nested hook can finish before a previous one, so use the
    # furthest previous end, never the span from first start to last end.
    def previous_end(partition_by=None):
        return Window(
            Max(Coalesce("end_ts", sampled_at)),
            partition_by=partition_by,
            order_by=["start_ts", "pk"],
            frame=RowRange(start=None, end=-1),
        )

    def duration(previous):
        start = Greatest("start_ts", Coalesce(F(previous), "start_ts"))
        return Greatest(Coalesce("end_ts", sampled_at), start) - start

    timings = results.annotate(crawl_end=previous_end(), url_end=previous_end("snapshot_id")).aggregate(
        active=Sum(duration("crawl_end")),
        per_url=Sum(duration("url_end"), filter=completed),
        timed=Count("snapshot_id", filter=completed, distinct=True),
    )
    return {
        "active_time": timings["active"].total_seconds() if timings["active"] is not None else None,
        "avg_snapshot_time": timings["per_url"].total_seconds() / timings["timed"] if timings["timed"] else None,
    }


def crawl_summary(crawl_id, *, snapshot_id=None, completed=None, total=None, active=False):
    """Sample sealed snapshot metadata without adding table scans to polls."""
    # A poll can land on any HTTP worker. Share the aggregate and its
    # refresh throttle on this host just like the collection totals.
    crawl_cache = caches["progress"]
    key = f"progress-crawl:{crawl_id}:{snapshot_id or 'all'}"
    summary = crawl_cache.get(key)
    # Small crawls may end before the next 30s sample. Use the status count
    # already in the header to refresh on completion, not every viewer poll.
    # Keep the longer throttle for large result histories.
    small = completed is not None and completed <= 100
    changed = small and summary is not None and summary["snapshots"] != completed
    if total and summary and not summary.get("first_snapshot_at"):
        changed = True
    # An expanded crawl can write files before a URL finishes. Keep the
    # normal throttle for long queues and collapsed cards.
    interval = 5 if active and total and total <= 100 else 30
    if (summary is None or changed or time() - summary["sampled_at"] >= interval) and _refresh_lock.acquire(blocking=False):
        try:
            refresh_due = crawl_cache.add(f"{key}:refresh", True, timeout=2 if small else 30)
        except Exception:
            _refresh_lock.release()
            raise
        if not refresh_due:
            _refresh_lock.release()
            return summary

        def refresh_counts():
            try:
                close_old_connections()
                from archivebox.core.models import Snapshot
                from archivebox.crawls.models import Crawl

                snapshots = Snapshot.objects.filter(crawl_id=crawl_id)
                if snapshot_id is not None:
                    snapshots = snapshots.filter(pk=snapshot_id)
                sampled_at = time()
                # The timeout starts at the first snapshot, even if still queued.
                # Include written output from in-flight URLs in disk usage.
                # Only sealed snapshots contribute to the per-URL average.
                sealed = Q(status=Snapshot.StatusChoices.SEALED)
                totals = snapshots.aggregate(
                    first_snapshot_at=Min("created_at"),
                    snapshots=Count("pk", filter=sealed),
                    unfinished=Count("pk", filter=Q(status__in=[Snapshot.StatusChoices.STARTED, Snapshot.StatusChoices.PAUSED])),
                    cancelled=Count("pk", filter=sealed & Q(downloaded_at__isnull=True)),
                    failed=failed_load_count(),
                    bytes=Sum("output_size", filter=sealed, default=0),
                    disk_bytes=Sum("output_size", default=0),
                )
                totals.update(active_time=None, avg_snapshot_time=None)
                if totals.pop("unfinished") or totals["snapshots"] > totals["cancelled"]:
                    # A large hook history must not hold up the runner or prevent
                    # the other totals from refreshing on a slow collection.
                    try:
                        with preview_query_budget(snapshots.db):
                            totals.update(capture_times(crawl_id, snapshot_id, datetime.fromtimestamp(sampled_at, UTC)))
                    except DatabaseError as error:
                        if not preview_timed_out(error):
                            raise
                        for field in ("active_time", "avg_snapshot_time"):
                            totals[field] = (summary or {}).get(field)
                if snapshot_id is None:
                    urls = Crawl.objects.filter(pk=crawl_id).values_list("urls", flat=True).first()
                    totals["urls_count"] = sum(1 for _, url in Crawl.iter_url_lines(urls or "") if url)
                totals["sampled_at"] = sampled_at
                crawl_cache.set(key, totals, timeout=3600)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh crawl totals")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # The refresh belongs to the request that scheduled it, including
            # its trace and user context, even if the response finishes first.
            Thread(target=refresh_context().run, args=(refresh_counts,), name="crawl-summary", daemon=True).start()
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

        def refresh_counts():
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
                    with preview_query_budget(snapshots.db):
                        # Count pending deletions with a separate index probe
                        # inside the same SQL statement. Two round trips could
                        # observe different snapshots during a concurrent delete.
                        deleting = (
                            snapshots.filter(permissions=PERMISSIONS_PUBLIC, status=Snapshot.DELETING_STATE)
                            .order_by()
                            .values("status")
                            .annotate(total=Count("*"))
                            .values("total")
                        )
                        totals = snapshots.filter(permissions__gte=PERMISSIONS_PUBLIC, permissions__lte=PERMISSIONS_PUBLIC).aggregate(
                            snapshots=Count("permissions") - Coalesce(Subquery(deleting), 0),
                        )
                else:
                    if user_id is not None:
                        from archivebox.core.permissions import scoped_records

                        snapshots = scoped_records(user, snapshots)
                    # COUNT(*) + SUM(output_size) can use Snapshot's covering size index.
                    # Snapshot.output_size is maintained when ArchiveResult sizes change.
                    with preview_query_budget(snapshots.db):
                        totals = snapshots.aggregate(snapshots=Count("*"), bytes=Sum("output_size"))
                    if user_id is None:
                        from archivebox.crawls.base_algorithm import live_runner_machines
                        from archivebox.machine.models import Machine, Process

                        # Show a starting server or untyped orchestrator before
                        # its runner registers. Active runners use the usual lease.
                        servers = Process.objects.filter(
                            Q(process_type=Process.TypeChoices.SERVER) | Q(process_type=Process.TypeChoices.ORCHESTRATOR, worker_type=""),
                            machine_id=OuterRef("pk"),
                            status=Process.StatusChoices.RUNNING,
                            modified_at__gte=Now() - timedelta(minutes=5),
                        )
                        nodes = live_runner_machines() | Machine.objects.filter(Exists(servers))
                        totals["nodes"] = {
                            (stats or {}).get("node") or host: (stats or {}).get("archivebox_version")
                            for host, stats in nodes.values_list("hostname", "stats")
                        }
                        # Count old layouts directly on the version index. A new
                        # capture between the collection total and a count of current
                        # layouts must not look like an upgrade of an older snapshot.
                        target = Snapshot._fs_current_version()
                        layouts = snapshots.order_by("fs_version").values_list("fs_version", flat=True)
                        oldest = layouts.first()
                        from archivebox.workers.archive_jobs import MIGRATE_WORKER_TYPE, archive_progress, clear_archive_progress

                        if oldest and oldest < target:
                            remaining = snapshots.filter(fs_version__lt=target).count()
                            done = totals["snapshots"] - remaining
                            previous = (summary or {}).get("migration")
                            now = time()
                            sample = dict(
                                done=done,
                                total=totals["snapshots"],
                                at=now,
                                started=now,
                                layouts="–".join(dict.fromkeys((oldest, layouts.last() or oldest))),
                            )
                            # Old rows can disappear through deletion while new
                            # captures arrive. Only when the backlog shrinks, use
                            # the created_at index to exclude those new captures.
                            if previous and remaining and now - previous["at"] <= 120:
                                removed = previous["total"] - previous["done"] - remaining
                                advanced = done - previous["done"]
                                if removed > 0 and advanced > 0:
                                    added = snapshots.filter(created_at__gte=datetime.fromtimestamp(previous["at"], UTC)).count()
                                    if advanced > added:
                                        sample["started"] = previous["started"] if previous.get("rate") else previous["at"]
                                        sample["rate"] = min(removed, advanced - added) / max(1, now - previous["at"])
                            # The initial HTML and the next live progress response
                            # must use the same sample, even on a cold page load.
                            totals["migration"] = sample
                            if sample.get("rate"):
                                archive_progress(
                                    MIGRATE_WORKER_TYPE,
                                    dict(done=done, total=totals["snapshots"], start=sample["started"], rate=sample["rate"]),
                                    detail=f"v{oldest} → v{target}",
                                )
                            elif previous and previous.get("rate"):
                                clear_archive_progress(MIGRATE_WORKER_TYPE)
                        elif not oldest or oldest == target == layouts.last():
                            # Only a fresh collection sample can confirm completion.
                            totals["migration"] = None
                            if (summary or {}).get("migration"):
                                clear_archive_progress(MIGRATE_WORKER_TYPE)
                totals["bytes"] = totals.get("bytes") or 0
                totals["sampled_at"] = time()
                # Retain old totals longer than the 60s refresh interval so a
                # slow/failed refresh does not force every tab back to a cold
                # count. Staleness is acceptable; blocking page loads is not.
                collection_cache.set(key, totals, timeout=3600)
            except Exception as error:
                # Keep the previous sample when the optional aggregate runs out of time.
                if not (isinstance(error, DatabaseError) and preview_timed_out(error)):
                    logging.getLogger(__name__).exception("Could not refresh collection totals")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # Plain threads otherwise drop the initiating request's context.
            Thread(target=refresh_context().run, args=(refresh_counts,), name="collection-summary", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start collection totals refresh")
    return summary


def snapshot_list_count(queryset, *, refresh=True):
    """Debounced display count; never an action scope."""
    from hashlib import sha256
    from django.core.exceptions import EmptyResultSet
    from django.db import connections

    queryset = queryset.order_by().prefetch_related(None).select_related(None)
    try:
        sql, params = queryset.query.sql_with_params()
    except EmptyResultSet:
        return {"count": 0, "sampled_at": time()}
    key = "snapshot-list-count:" + sha256(repr((queryset.db, sql, params)).encode()).hexdigest()
    summary = cache.get(key)
    # Uncommitted test/admin transactions must not launch another connection
    # that waits on their writes or counts a different version of those rows.
    if not refresh or connections[queryset.db].in_atomic_block:
        return summary
    if (summary is None or time() - summary["sampled_at"] >= 60) and _refresh_lock.acquire(blocking=False):
        if not cache.add(f"{key}:refresh", True, timeout=60):
            _refresh_lock.release()
            return summary

        def refresh_counts():
            try:
                close_old_connections()
                from django_abx_search.pagination.paginators import queryset_page_count

                count = queryset_page_count(queryset)
                if count is not None:
                    cache.set(key, {"count": count, "sampled_at": time()}, timeout=3600)
            except Exception:
                logging.getLogger(__name__).exception("Could not refresh snapshot list count")
            finally:
                connections.close_all()
                _refresh_lock.release()

        try:
            # Attribute this count to its requesting page, not an orphan SQL span.
            Thread(target=refresh_context().run, args=(refresh_counts,), name="snapshot-list-count", daemon=True).start()
        except RuntimeError:
            _refresh_lock.release()
            logging.getLogger(__name__).exception("Could not start snapshot list count refresh")
    return summary
