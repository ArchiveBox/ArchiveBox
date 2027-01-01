from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from abx_dl.events import CrawlCleanupEvent, CrawlCompletedEvent, CrawlSetupEvent, CrawlStartEvent
from abx_dl.services.base import BaseService
from django_abx_model_workers.claims import claim_lost
from django_abx_model_workers.events import TaskSetReleaseEvent
from django_abxbus import db_context
from asgiref.sync import sync_to_async
from archivebox.workers.models import ACTIVE_STATE_LEASE_SECONDS


class CrawlService(BaseService):
    LISTENS_TO = [CrawlSetupEvent, CrawlStartEvent, CrawlCleanupEvent, CrawlCompletedEvent, TaskSetReleaseEvent]
    EMITS = []

    def __init__(self, bus, *, crawl_id: str):
        from archivebox.crawls.models import Crawl

        self.crawl_id = crawl_id
        self.active = Crawl.objects.filter(id=crawl_id).exclude(status__in=Crawl.INACTIVE_STATES)
        super().__init__(bus)
        self.bus.on(TaskSetReleaseEvent, self.on_TaskSetReleaseEvent)
        self.bus.on(CrawlSetupEvent, self.mark_active)
        self.bus.on(CrawlStartEvent, self.mark_active)
        self.bus.on(CrawlCleanupEvent, self.mark_active)
        self.bus.on(CrawlCompletedEvent, self.on_CrawlCompletedEvent__save_to_db)

    async def mark_active(self, event: CrawlSetupEvent | CrawlStartEvent | CrawlCleanupEvent) -> None:
        from archivebox.crawls.models import Crawl

        if claim_lost():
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
        if claim_lost():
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
        if crawl.status in Crawl.INACTIVE_STATES:
            return
        is_finished = not await crawl.snapshot_set.filter(status__in=Snapshot.OPEN_STATES).aexists()
        await self.active.aupdate(
            status=Crawl.StatusChoices.SEALED if is_finished else Crawl.StatusChoices.STARTED,
            retry_at=None if is_finished else timezone.now(),
            modified_at=timezone.now(),
        )

    async def on_TaskSetReleaseEvent(self, event: TaskSetReleaseEvent) -> None:
        if not claim_lost():
            async with db_context():
                await sync_to_async(self.release)()

    def release(self) -> None:
        from archivebox.crawls.models import Crawl
        from archivebox.core.models import Snapshot

        crawl = Crawl.objects.get(id=self.crawl_id)
        if crawl.status in Crawl.INACTIVE_STATES:
            return
        # An empty/deduplicated intake never started an execution lifecycle.
        # Retire that queue row without preparing a browser. For actual captures,
        # only the CrawlCompleted projector may seal, never this shutdown path.
        if not crawl.snapshot_set.exists():
            if crawl.status == Crawl.StatusChoices.STARTED:
                crawl.seal()
            else:
                crawl.update_and_requeue(status=Crawl.StatusChoices.SEALED, retry_at=None)
            return
        # This attempt is over. Keep the next child's deadline, including
        # server cooldowns, instead of leaving the parent's processing lease.
        remaining = crawl.snapshot_set.filter(status__in=Snapshot.OPEN_STATES)
        next_retry = remaining.order_by("retry_at").values_list("retry_at", flat=True).first()
        crawl.safe_update(
            {"status": Crawl.StatusChoices.QUEUED, "retry_at": next_retry or timezone.now()},
            extra_filter={"status": crawl.status, "retry_at": crawl.retry_at},
            refresh=False,
        )

    def prepare(self, crawl) -> str:
        from archivebox.api.webhook_events import emit_event

        if crawl.status == crawl.StatusChoices.QUEUED:
            emit_event(crawl, "BEFORE_QUEUE")
            crawl.refresh_from_db()
        urls = crawl.get_urls_list()
        return urls[0] if urls else ""

    def prepare_output(self, crawl) -> str:
        from pathlib import Path
        from django.conf import settings

        # Crawl.output_dir no longer probes for pre-0.9.4 hyphenated dirs (it
        # is read by request handlers). Link one into place before writing.
        crawl.migrate_legacy_output_dir()
        # Crawl hooks also overwrite their own indexes. Only this machine's
        # existing upload checkpoint authorizes replacing those paths.
        if "archive_remote" in settings.STORAGES:
            from archivebox.storage.backends import archive_storage
            from archivebox.storage.workers import checkpoint_path, prepare_rerun

            if checkpoint_path(archive_storage(), crawl).is_file():
                prepare_rerun(crawl)
        directory = str(crawl.output_dir)
        Path(directory).mkdir(parents=True, exist_ok=True)
        return directory
