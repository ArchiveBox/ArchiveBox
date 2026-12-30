"""The scheduling decisions CrawlRunner delegates to each crawl algorithm."""

from __future__ import annotations

from abc import ABC, abstractmethod
from functools import cache
from django_model_workers.queues import QueuePolicy, live_machines
from asyncio import Event, Task
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import ExitStack
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from abx_dl.models import Hook, Plugin
    from abx_dl.services.crawl_service import CrawlService
    from abx_dl.services.snapshot_service import SnapshotService


type StartProfile = Callable[[Callable[[ExitStack], None], ExitStack], None]


class BaseAlgorithm(ABC):
    # Keep the choices explicit in each implementation so a new algorithm
    # can't accidentally inherit another algorithm's scheduling policy.
    waiting_for_host = 0
    initial: int
    parallel: bool
    start_profile: StartProfile | None
    setup: Task | None
    refill: Event | None
    snapshot_service: Callable[..., SnapshotService]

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
    async def first_batch[K](
        self,
        snapshot_ids: Sequence[K],
        slots: int,
        pending: Callable[[Sequence[K | str], int], Awaitable[list[K]]],
    ) -> Iterable[K]: ...

    @abstractmethod
    async def crawl_service(
        self,
        install_plugins: list[Plugin],
        setup_hooks: list[tuple[Plugin, Hook]],
        install: Callable[[list[Plugin]], Awaitable[None]],
        finish_setup: Callable[[list[Plugin]], Awaitable[None]],
    ) -> Callable[..., CrawlService]: ...


@cache
def queue_policy():
    from archivebox.crawls.affinity import matches_current_machine
    from archivebox.crawls.locks import owned_crawl_ids
    from archivebox.crawls.models import Crawl
    from archivebox.core.models import Snapshot
    from archivebox.misc.db import uses_crawl_claims

    # Prefer new submissions but preserve breadth-first URL order within
    # each crawl. A running browser yields only to a new submission.
    return QueuePolicy(
        groups=Crawl,
        tasks=Snapshot,
        relation="crawl",
        children="snapshot_set",
        group_states=Crawl.RUNNABLE_STATES,
        task_states=Snapshot.RUNNABLE_STATES,
        task_order=("depth", "created_at", "pk"),
        oldest=("retry_at", "created_at"),
        newest=("-retry_at", "-created_at"),
        shared=uses_crawl_claims,
        owned=owned_crawl_ids,
        live=lambda: owned_crawl_ids(live_only=True),
        affinity="config__CRAWL_AFFINITY",
        matches=matches_current_machine,
    )


def live_runner_machines():
    from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
    from archivebox.machine.models import Machine, Process

    return live_machines(
        Machine.objects.all(),
        Process.objects.filter(
            process_type=Process.TypeChoices.ORCHESTRATOR,
            worker_type=RUNNER_ACTIVE_WORKER_TYPE,
            status=Process.StatusChoices.RUNNING,
        ),
    )


def preferred_crawl_id(active_snapshots, *, spare=False):
    from django.db.models.functions import Substr
    from archivebox.core.domain_grouping import domain_key_from_url
    from archivebox.machine.models import Machine

    return queue_policy().preferred(
        active_snapshots,
        machines=live_runner_machines(),
        machine_id=Machine.current().pk,
        orders=("-retry_at", "created_at", "?"),
        resource="reversed_domain",
        fallback=Substr("urls", 1, 1024),
        resolve=lambda seed: domain_key_from_url(seed.partition("\n")[0].strip()),
        spare=spare,
    )


def snapshot_admission(config, iface=None):
    from archivebox.plugins.discovery import plugin_modules
    from archivebox.plugins.host import host

    for limits in plugin_modules("limits").values():
        if check := limits.get_snapshot_admission(host, config, iface.ip_public if iface else None):
            return check
    return None


def ready_snapshots(pending, busy, algorithm, slots, admit, crawl_id):
    from archivebox.core.domain_grouping import domain_authority_from_key, domain_label_from_key
    from archivebox.crawls.locks import defer_crawl_on_machine
    from archivebox.progressmonitor.collection import record_rate_limits

    return queue_policy().ready(
        pending,
        busy,
        slots,
        group_id=crawl_id,
        resource="reversed_domain",
        select=algorithm.pending_snapshots,
        admit=lambda key, now: admit(domain_label_from_key(key), now, authority=domain_authority_from_key(key)),
        defer=defer_crawl_on_machine,
        report=record_rate_limits,
    )
