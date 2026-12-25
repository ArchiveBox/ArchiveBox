"""urls-one-by-one runs the ordered abx-dl hooks for each admitted URL."""

from abx_dl.services import crawl_service, snapshot_service

from archivebox.crawls.base_algorithm import BaseAlgorithm


class AlgorithmURLsOneByOne(BaseAlgorithm):
    def __init__(self, plugins, depth: int, window: int, config, start_profile=None):
        # Start with one URL until the runner knows how much memory a snapshot uses.
        self.initial = 1
        # Copy the profile and finish shared setup before starting any hooks on a URL.
        self.start_profile = None
        self.setup = None
        self.snapshot_service = SnapshotService
        # Refill on snapshot completion. Individual hooks never request another URL.
        self.parallel = False
        self.refill = None

    def stream_urls(self):
        # Discover child URLs from the completed parser outputs.
        return False

    def active(self, tracked):
        # Each URL keeps its slot through the last saved-file hook.
        return tracked

    def update_limits(self, config):
        # No plugin queues. The runner passes the live window to capacity().
        pass

    def capacity(self, tracked, window):
        return tracked, window - tracked

    def pending_snapshots(self, pending, busy, slots):
        # Keep the runner's depth and creation order, including repeated hosts.
        return pending.values_list("pk", "reversed_domain")[:slots]

    async def first_batch(self, snapshot_ids, slots, pending):
        return snapshot_ids[:slots]

    async def crawl_service(self, install_plugins, setup_hooks, install, finish_setup):
        # abx-dl runs CrawlSetup hooks in order before the first snapshot
        # and stops the shared processes at CrawlCleanup after the last one.
        await finish_setup(install_plugins)
        return crawl_service.CrawlService


class SnapshotService(snapshot_service.SnapshotService):
    def on_SnapshotEvent__for_hook(self, plugin, hook, patterns, stop):
        # Use abx-dl's default hook order. Foreground hooks finish in turn.
        # Background hooks can overlap until a consumer needs their output
        # groups or requests cleanup before reading the final files.
        return super().on_SnapshotEvent__for_hook(plugin, hook, patterns, stop)
