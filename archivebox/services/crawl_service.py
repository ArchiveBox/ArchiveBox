from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from abx_dl.events import CrawlCleanupEvent, CrawlCompletedEvent, CrawlSetupEvent, CrawlStartEvent
from abx_dl.services.base import BaseService
from archivebox.crawls.locks import crawl_claim_lost
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS


class CrawlService(BaseService):
    LISTENS_TO = [CrawlSetupEvent, CrawlStartEvent, CrawlCleanupEvent, CrawlCompletedEvent]
    EMITS = []

    def __init__(self, bus, *, crawl_id: str):
        from archivebox.crawls.models import Crawl

        self.crawl_id = crawl_id
        self.active = Crawl.objects.filter(id=crawl_id).exclude(status__in=Crawl.INACTIVE_STATES)
        super().__init__(bus)
        self.bus.on(CrawlSetupEvent, self.mark_active)
        self.bus.on(CrawlStartEvent, self.mark_active)
        self.bus.on(CrawlCleanupEvent, self.mark_active)
        self.bus.on(CrawlCompletedEvent, self.on_CrawlCompletedEvent__save_to_db)

    async def mark_active(self, event: CrawlSetupEvent | CrawlStartEvent | CrawlCleanupEvent) -> None:
        from archivebox.crawls.models import Crawl

        if crawl_claim_lost():
            return
        # Cleanup releases the delay, but discovery can still add work. Only
        # the completion event can settle the crawl after that work is visible.
        retry_at = timezone.now()
        if not isinstance(event, CrawlCleanupEvent):
            retry_at += timedelta(seconds=ACTIVE_STATE_LEASE_SECONDS)
        await self.active.aupdate(
            status=Crawl.StatusChoices.STARTED,
            retry_at=retry_at,
            modified_at=timezone.now(),
        )

    async def on_CrawlCompletedEvent__save_to_db(self, event: CrawlCompletedEvent) -> None:
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot
        from archivebox.misc.util import sanitize_html_text
        from django.db.models import F, Value
        from django.db.models.functions import Concat

        # Cancellation after a lost renewal can still emit completion events.
        # They must never seal or requeue the successor's crawl.
        if crawl_claim_lost():
            return
        crawl = await Crawl.objects.aget(id=self.crawl_id)
        if event.error:
            # abx-dl reports a settled failed execution through the same terminal
            # fact as a successful one. Preserve that error even when queued
            # children keep the crawl runnable; neither a seal nor a requeue
            # should silently turn the failed cleanup into success. Append in
            # SQL so a concurrent user's notes edit is not overwritten.
            error = sanitize_html_text(event.error)
            await (
                Crawl.objects.filter(id=self.crawl_id)
                .exclude(notes__contains=error)
                .aupdate(
                    notes=Concat(F("notes"), Value("\n"), Value(error)),
                    modified_at=timezone.now(),
                )
            )
        if crawl.is_paused or crawl.status == Crawl.StatusChoices.SEALED:
            return
        is_finished = not await crawl.snapshot_set.filter(status__in=Snapshot.OPEN_STATES).aexists()
        await self.active.aupdate(
            status=Crawl.StatusChoices.SEALED if is_finished else Crawl.StatusChoices.STARTED,
            retry_at=None if is_finished else timezone.now(),
            modified_at=timezone.now(),
        )
