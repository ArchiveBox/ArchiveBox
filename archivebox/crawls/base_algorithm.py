"""The scheduling decisions CrawlRunner delegates to each crawl algorithm."""

from abc import ABC, abstractmethod
from asyncio import Event, Task
from collections.abc import Callable, Iterable
from uuid import UUID


class BaseAlgorithm(ABC):
    # Keep the choices explicit in each implementation so a new algorithm
    # can't accidentally inherit another algorithm's scheduling policy.
    waiting_for_host = 0
    initial: int
    parallel: bool
    start_profile: Callable | None
    setup: Task | None
    refill: Event | None
    snapshot_service: Callable

    @abstractmethod
    def __init__(self, plugins, depth: int, window: int, config, start_profile=None): ...

    @abstractmethod
    def stream_urls(self) -> bool: ...

    @abstractmethod
    def active(self, tracked: int) -> int:
        """Count the snapshots contributing to the memory sample."""

    @abstractmethod
    def update_limits(self, config) -> None: ...

    @abstractmethod
    def capacity(self, tracked: int, window: int) -> tuple[int, int]:
        """Return active captures and remaining slots for new URLs."""

    @abstractmethod
    def pending_snapshots(self, pending, busy, slots) -> Iterable[tuple[UUID, str]]: ...

    @abstractmethod
    async def first_batch(self, snapshot_ids, slots, pending) -> Iterable[str]: ...

    @abstractmethod
    async def crawl_service(self, install_plugins, setup_hooks, install, finish_setup) -> Callable: ...


# A shared queue may have peers on other networks. Leave those rows due
# and skip the crawl only on this runner until the next admission.
deferred_crawls = {}


def live_runner_machines():
    """One row per machine with a fresh runner heartbeat, including idle runners."""
    from datetime import timedelta

    from django.db.models import Exists, OuterRef
    from django.db.models.functions import Now

    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Machine, Process
    from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS

    # Only the owner can check its PID namespace. A crashed container may
    # leave RUNNING rows behind, so require a recent database heartbeat.
    runners = Process.objects.filter(
        machine_id=OuterRef("pk"),
        process_type=Process.TypeChoices.ORCHESTRATOR,
        worker_type=RUNNER_ACTIVE_WORKER_TYPE,
        status=Process.StatusChoices.RUNNING,
        modified_at__gt=Now() - timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS),
    )
    return Machine.objects.filter(Exists(runners))


def preferred_crawl_id(active_snapshots, *, spare=False):
    from django.db.models import OuterRef, Q, Subquery
    from django.db.models.fields.json import KT
    from django.db.models.functions import Substr
    from django.utils import timezone

    from archivebox.crawls.affinity import matches_current_machine
    from archivebox.crawls.locks import owned_crawl_ids
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine

    from archivebox.core.domain_grouping import domain_key_from_url
    from archivebox.core.models import Snapshot

    # Count live machines before this one instead of assigning permanent roles.
    # Stale heartbeats can only affect order. The claim still decides ownership.
    rank = live_runner_machines().filter(pk__lt=Machine.current().pk).count() % 3
    # A reservation alone can outlive a pause or a rate limit. Only live
    # captures compete for a host. This is a scheduling preference, never
    # another lease or a reason for a free node to stop taking work.
    busy = set(
        Snapshot.objects.filter(status=Snapshot.StatusChoices.STARTED, crawl_id__in=owned_crawl_ids(live_only=True))
        .order_by()
        .values_list("reversed_domain", flat=True),
    )
    if not busy and not rank and not spare:
        return None  # keep normal newest-first priority, including retries
    # Sample parents once each regardless of URL count, including unparsed adds.
    now = timezone.now()
    unparsed = Crawl.objects.filter(status=Crawl.StatusChoices.QUEUED, retry_at__lte=now, snapshot_set__isnull=True)
    eligible = Crawl.objects.filter(Q(pk__in=active_snapshots.values("crawl_id")) | Q(pk__in=unparsed), status__in=Crawl.RUNNABLE_STATES)
    delayed = [pk for pk, until in deferred_crawls.items() if until > now.timestamp()]
    eligible = eligible.exclude(pk__in=owned_crawl_ids()).exclude(pk__in=delayed)
    if spare:
        # A refill runs inside the current claim. Never select that claim
        # again, including when its next URL belongs to an unrelated host.
        eligible = eligible.exclude(pk__in=owned_crawl_ids(live_only=True))
    ordered = eligible.order_by(("-retry_at", "created_at", "?")[rank], "pk")
    if not busy and not spare:
        rows = ordered.values_list("pk", KT("config__CRAWL_AFFINITY"))
        return next((pk for pk, query in rows.iterator(chunk_size=64) if matches_current_machine(query)), None)

    # A queued add has no children until its first claim. Read just the
    # seed, never the full URL list. Once parsed, follow the runner's BFS.
    head = active_snapshots.filter(crawl_id=OuterRef("pk")).order_by("depth", "created_at", "pk")
    candidates = ordered.annotate(
        host=Subquery(head.values("reversed_domain")[:1]),
        seed=Substr("urls", 1, 1024),
    ).values_list("pk", "host", "seed", KT("config__CRAWL_AFFINITY"))
    first = None
    for pk, host, seed, query in candidates.iterator(chunk_size=64):
        if not matches_current_machine(query):
            continue
        first = first or pk
        if (host or domain_key_from_url(seed.partition("\n")[0].strip())) not in busy:
            return pk
    return None if spare else first


def snapshot_admission(config, iface=None):
    from archivebox.plugins.discovery import plugin_modules
    from archivebox.plugins.host import host

    for limits in plugin_modules("limits").values():
        if check := limits.get_snapshot_admission(host, config, iface.ip_public if iface else None):
            return check
    return None


def ready_snapshots(pending, busy, algorithm, slots, admit, crawl_id):
    from datetime import datetime, UTC
    from django.utils import timezone
    from archivebox.core.domain_grouping import domain_authority_from_key, domain_label_from_key
    from archivebox.misc.db import uses_crawl_claims

    # A rate limit applies to a site, not a crawl. If a whole window is
    # blocked, skip those hosts for this pass so even a long run of links
    # to one site cannot hide unrelated work. Keep the original queryset
    # for scheduling the blocked rows if there really is no work left.
    now = timezone.now().timestamp()
    ready, blocked, blocked_hosts = [], {}, set()
    limit = max(64, slots)
    while not ready:
        remaining = pending.exclude(reversed_domain__in=blocked_hosts) if blocked_hosts else pending
        candidates = list(algorithm.pending_snapshots(remaining, busy, limit))
        for pk, key in candidates:
            due = admit(domain_label_from_key(key), now, authority=domain_authority_from_key(key)) if key else None
            if due:
                blocked[pk] = due
                blocked_hosts.add(key)
            else:
                ready.append(pk)
                if len(ready) == slots:
                    return ready
        if len(candidates) < limit:
            break

    if blocked and not ready:
        from archivebox.progressmonitor.collection import record_rate_limits

        earliest = min(blocked.values())
        retry_at = None
        if uses_crawl_claims():
            from archivebox.crawls.locks import defer_crawl_on_machine

            # Bound the scheduler's SQL exclusion list even for very long delays.
            if len(deferred_crawls) >= 512:
                deferred_crawls.pop(next(iter(deferred_crawls)), None)
            deferred_crawls[crawl_id] = earliest
            defer_crawl_on_machine(crawl_id, earliest)
        else:
            # Recheck the batch at its first deadline. The original queryset
            # excludes leased work, cancellation and concurrent rescheduling.
            retry_at = datetime.fromtimestamp(earliest, UTC)
            pending.filter(pk__in=blocked).update(retry_at=retry_at)
        record_rate_limits(crawl_id, blocked, retry_at)
    return ready
