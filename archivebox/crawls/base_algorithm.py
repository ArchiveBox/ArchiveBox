"""The scheduling decisions CrawlRunner delegates to each crawl algorithm."""

from abc import ABC, abstractmethod
from asyncio import Event, Task
from collections.abc import Callable


class BaseAlgorithm(ABC):
    # Keep the choices explicit in each implementation so a new algorithm
    # can't accidentally inherit another algorithm's scheduling policy.
    initial: int
    task_limit: int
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
    def capacity(self, tracked: int, window: int) -> tuple[int, int]:
        """Return active captures and remaining slots for new URLs."""

    @abstractmethod
    def pending_snapshots(self, pending, busy, slots): ...

    @abstractmethod
    async def first_batch(self, snapshot_ids, slots, pending): ...

    @abstractmethod
    async def crawl_service(self, install_plugins, setup_hooks, install, finish_setup) -> Callable: ...


# A shared queue may have peers on other networks. Leave those rows due
# and skip the crawl only on this runner until the next admission.
deferred_crawls = {}


def snapshot_admission(config, iface=None):
    from archivebox.plugins.discovery import get_plugin_apps
    from archivebox.plugins.host import host

    for app in get_plugin_apps().values():
        if factory := getattr(app, "get_snapshot_admission", None):
            if check := factory(host, config, iface.ip_public if iface else None):
                return check
    return None


def ready_snapshots(pending, candidates, slots, admit, crawl_id):
    from datetime import datetime, UTC
    from django.utils import timezone
    from archivebox.core.domain_grouping import domain_label_from_key
    from archivebox.misc.db import uses_crawl_claims

    # Claim no process, semaphore or browser while waiting. Inspect a bounded
    # window in queue order, letting unrelated domains use the available slots.
    now = timezone.now().timestamp()
    ready, blocked = [], {}
    for pk, key in candidates:
        due = admit(domain_label_from_key(key), now) if key else None
        if due:
            blocked[pk] = due
        else:
            ready.append(pk)
            if len(ready) == slots:
                break

    if blocked and not ready:
        from archivebox.progressmonitor.collection import record_rate_limits

        earliest = min(blocked.values())
        retry_at = None
        if uses_crawl_claims():
            # Bound the scheduler's SQL exclusion list even for very long delays.
            if len(deferred_crawls) >= 512:
                deferred_crawls.pop(next(iter(deferred_crawls)), None)
            deferred_crawls[crawl_id] = earliest
        else:
            # Recheck the batch at its first deadline. The original queryset
            # excludes leased work, cancellation and concurrent rescheduling.
            retry_at = datetime.fromtimestamp(earliest, UTC)
            pending.filter(pk__in=blocked).update(retry_at=retry_at)
        record_rate_limits(crawl_id, blocked, retry_at)
    return ready
