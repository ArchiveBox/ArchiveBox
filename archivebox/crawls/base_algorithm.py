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
    def pending_snapshot_ids(self, pending, busy, slots): ...

    @abstractmethod
    async def first_batch(self, snapshot_ids, slots, pending): ...

    @abstractmethod
    async def crawl_service(self, install_plugins, setup_hooks, install, finish_setup) -> Callable: ...
