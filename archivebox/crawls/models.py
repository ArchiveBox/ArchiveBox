__package__ = "archivebox.crawls"

from typing import TYPE_CHECKING, Any, cast
from collections.abc import Iterable, Iterator, Mapping
import uuid
import json
import re
from datetime import datetime, timedelta
from django_compact_uuid import CompactUUIDField, compact_uuid, uuid7
from pathlib import Path

from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.db.models.fields.json import KT
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.conf import settings
from django.urls import reverse_lazy
from django.utils import timezone
from archivebox.config.common import rprint as print
from archivebox.core.permissions import PERMISSIONS_VALUES, normalize_permissions

from django_abx_search.pagination.models import PagedQuerySet
from django_url_rules.filters import normalize_domain, split_filter_patterns, url_passes_compiled_filters
from archivebox.config.url_presets import normalize_preset_host, url_presets
from archivebox.base_models.models import (
    ModelWithUUID,
    ModelWithDeleteAfter,
    ModelWithOutputDir,
    ModelWithConfig,
    ModelWithNotes,
    ModelWithHealthStats,
    get_or_create_system_user_pk,
)
from archivebox.workers.models import RETRY_AT_MAX, ModelWithQueue
from django_schedule_presets.schedule_util import next_run_for_schedule, validate_schedule
from archivebox.misc.util import equivalent_urls, htmlencode, iri_to_uri, parse_date, sanitize_html_text, validate_url

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager
    from django.utils.datastructures import _IndexableCollection
    from archivebox.core.models import Snapshot


class CrawlSchedule(ModelWithUUID, ModelWithNotes):
    emoji: str = "📅"
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, default=get_or_create_system_user_pk, null=False)
    modified_at = models.DateTimeField(auto_now=True)

    template: "Crawl" = models.ForeignKey("Crawl", on_delete=models.CASCADE, null=False, blank=False)  # type: ignore
    schedule = models.CharField(max_length=64, blank=False, null=False)
    is_enabled = models.BooleanField(default=True)
    config = models.JSONField(default=dict, null=True, blank=True)
    label = models.CharField(max_length=64, blank=True, null=False, default="")
    notes = models.TextField(blank=True, null=False, default="")

    template_id: uuid.UUID
    crawl_set: "RelatedManager[Crawl]"

    class Meta(ModelWithUUID.Meta, ModelWithNotes.Meta):
        app_label = "crawls"
        verbose_name = "Scheduled Crawl"
        verbose_name_plural = "Scheduled Crawls"

    def __str__(self) -> str:
        urls_preview = self.template.urls[:64] if self.template and self.template.urls else ""
        return f"[{self.id}] {urls_preview} @ {self.schedule}"

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_any", args=[self.id]))

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")

        if update_fields is None or "label" in update_fields:
            self.label = sanitize_html_text(self.label).strip()
        if update_fields is None or "notes" in update_fields:
            self.notes = sanitize_html_text(self.notes)
        self.schedule = (self.schedule or "").strip()
        validate_schedule(self.schedule)
        self.label = self.label or (sanitize_html_text(self.template.label).strip() if self.template else "")
        super().save(*args, **kwargs)
        if self.template:
            self.template.safe_update(
                {
                    "schedule_id": self.pk,
                    "modified_at": timezone.now(),
                },
                refresh=False,
            )
            self.template.schedule_id = self.pk
            self.template.schedule = self

    @property
    def last_run_at(self):
        if self.kind == "update":
            return self.modified_at
        # The scheduler projects this scalar with its schedule query. Ordinary
        # callers still read fresh rows; the annotation lives only on that pass.
        if "_last_run_created_at" in self.__dict__:
            latest_created_at = self.__dict__["_last_run_created_at"]
        else:
            latest_created_at = self.crawl_set.order_by("-created_at").values_list("created_at", flat=True).first()
        if latest_created_at is not None:
            return latest_created_at
        if self.template:
            return self.template.created_at
        return self.created_at

    @property
    def next_run_at(self):
        return next_run_for_schedule(self.schedule, self.last_run_at)

    def is_due(self, now=None) -> bool:
        now = now or timezone.now()
        return self.is_enabled and self.next_run_at <= now

    @property
    def kind(self) -> str:
        return str((self.config or {}).get("SCHEDULE_KIND") or "crawl")

    def dispatch_if_due(self, now) -> None:
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        # Two nodes may have read the same annotated last_run_at. Recheck
        # under a short row lock and commit the new run before releasing it.
        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            schedule = type(self).objects.select_for_update().filter(pk=self.pk).first()
            if not schedule or not schedule.is_due(now):
                return
            if schedule.kind != "update":
                schedule.enqueue(queued_at=now)
                return
            type(self).objects.filter(pk=self.pk).update(modified_at=now)
        # Maintenance can access storage, so publish its start first.
        from archivebox.cli.archivebox_update import run_scheduled_maintenance

        run_scheduled_maintenance()

    def dispatch(self, queued_at=None) -> "Crawl | None":
        """Run maintenance directly or enqueue one ordinary Crawl."""
        queued_at = queued_at or timezone.now()
        if self.kind == "update":
            from archivebox.cli.archivebox_update import run_scheduled_maintenance

            run_scheduled_maintenance()
            type(self).objects.filter(pk=self.pk).update(modified_at=queued_at)
            self.modified_at = queued_at
            return None
        return self.enqueue(queued_at=queued_at)

    def enqueue(self, queued_at=None) -> "Crawl":
        queued_at = queued_at or timezone.now()
        template = self.template
        label = template.label or self.label
        # Template config is frozen; new runs must resolve current persona defaults.
        crawl_config = {key: value for key, value in (self.config or {}).items() if key != "SCHEDULE_KIND"}

        crawl = Crawl.objects.create(
            urls=template.urls,
            config=crawl_config,
            max_depth=template.max_depth,
            tags_str=template.tags_str,
            folder_id=Crawl.objects.filter(pk=template.pk).values_list("folder_id", flat=True).first(),
            persona_id=template.persona_id,
            label=label,
            notes=template.notes,
            schedule=self,
            status=Crawl.StatusChoices.QUEUED,
            retry_at=queued_at,
            created_by=template.created_by,
        )
        # A dispatch changes this schedule even within the current pass.
        vars(self).pop("_last_run_created_at", None)
        return crawl


class CrawlQuerySet(PagedQuerySet):
    def active_for_delete(self):
        from archivebox.core.models import Snapshot

        # A paused or cancelled crawl can still have a writer winding down.
        writers = Snapshot.objects.filter(
            crawl_id=models.OuterRef("pk"),
            status__in=[Snapshot.StatusChoices.STARTED, Snapshot.DELETING_STATE],
        )
        return self.filter(Q(status=Crawl.StatusChoices.STARTED) | models.Exists(writers))

    def pause(self) -> int:
        # Admin changelist actions must stay set-based. Calling crawl.pause()
        # here fans out into per-crawl and per-snapshot writes and can
        # hold SQLite behind the request for minutes on large archives. The
        # Crawl row is the scheduler signal; the runner observes PAUSED and
        # owns child-row lifecycle work.
        return self.exclude(status__in=Crawl.INACTIVE_STATES).update(
            status=Crawl.StatusChoices.PAUSED,
            retry_at=RETRY_AT_MAX,
            modified_at=timezone.now(),
        )

    def resume(self) -> int:
        from archivebox.core.models import Snapshot

        now = timezone.now()
        # Requeue paused children before changing their parents' eligibility.
        # Keep both writes atomic and the selected IDs in SQL: select-all may
        # span more crawls than SQLite permits bound parameters. Scheduling
        # preserves capture history; the runner restarts each interrupted
        # snapshot's hooks, which may overwrite their previous output.
        with transaction.atomic():
            paused_crawls = self.filter(status=Crawl.StatusChoices.PAUSED).order_by().values("pk")
            Snapshot.objects.filter(crawl_id__in=paused_crawls).resume_paused(when=now, modified_at=now)
            return self.filter(status__in=Crawl.INACTIVE_STATES).update(
                status=Crawl.StatusChoices.QUEUED,
                retry_at=now,
                modified_at=now,
            )

    def seal(self) -> int | None:
        from archivebox.core.models import Snapshot

        now = timezone.now()
        crawl_ids = list(self.exclude(status=Crawl.StatusChoices.SEALED).values_list("pk", flat=True))
        if not crawl_ids:
            return None

        Snapshot.objects.filter(crawl_id__in=crawl_ids).schedule_for_sealing(when=now)
        return (
            Crawl.objects.filter(pk__in=crawl_ids)
            .exclude(status=Crawl.StatusChoices.SEALED)
            .update(
                status=Crawl.StatusChoices.SEALED,
                retry_at=now,
                modified_at=now,
            )
        )

    def update(self, **kwargs):
        from archivebox.api.webhook_events import track_lifecycle_update
        from archivebox.api.webhook_membership import track_membership
        from archivebox.core.models import Snapshot

        with (
            track_lifecycle_update(self, kwargs),
            track_membership(lambda: Snapshot.objects.filter(crawl__in=self).values_list("pk", flat=True)),
        ):
            if "created_by" in kwargs or "created_by_id" in kwargs:
                from archivebox.workers.filesystem_background_jobs import queue_owner_changes

                with transaction.atomic(using=self.db):
                    count = queue_owner_changes(self, "created_by", kwargs.pop("created_by", kwargs.pop("created_by_id", None)))
                    return super().update(**kwargs) if kwargs else count
            return super().update(**kwargs)


class Crawl(ModelWithDeleteAfter, ModelWithOutputDir, ModelWithConfig, ModelWithHealthStats, ModelWithQueue):
    emoji: str = "🕷️"
    objects = CrawlQuerySet.as_manager()

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, default=get_or_create_system_user_pk, null=False)
    modified_at = models.DateTimeField(auto_now=True)

    urls = models.TextField(blank=False, null=False, help_text="Newline-separated list of URLs to crawl")
    config = models.JSONField(default=dict, null=True, blank=True)
    permissions = models.GeneratedField(
        expression=KT("config__PERMISSIONS"),
        output_field=models.CharField(max_length=16, null=True),
        db_persist=True,
        db_index=True,
        editable=False,
    )
    max_depth = models.PositiveSmallIntegerField(default=0, validators=[MinValueValidator(0), MaxValueValidator(4)])
    tags_str = models.CharField(max_length=1024, blank=True, null=False, default="")
    folder = models.ForeignKey("core.Folder", on_delete=models.SET_NULL, null=True, blank=True, related_name="crawls")
    persona = models.ForeignKey(
        "personas.Persona",
        db_column="persona_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crawls",
    )
    label = models.CharField(max_length=64, blank=True, null=False, default="")
    notes = models.TextField(blank=True, null=False, default="")
    schedule = models.ForeignKey(CrawlSchedule, on_delete=models.SET_NULL, null=True, blank=True, editable=True)

    status = ModelWithQueue.StatusField(
        choices=ModelWithQueue.StatusChoices,
        default=ModelWithQueue.StatusChoices.QUEUED,
    )
    retry_at = ModelWithQueue.RetryAtField(default=timezone.now)

    retry_at_field_name = "retry_at"
    state_field_name = "status"
    StatusChoices = ModelWithQueue.StatusChoices
    INITIAL_STATE = StatusChoices.QUEUED
    ACTIVE_STATE = StatusChoices.STARTED
    FINAL_STATES = (StatusChoices.SEALED,)
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, ACTIVE_STATE)
    active_state = StatusChoices.STARTED
    delete_after_final_statuses = (StatusChoices.SEALED,)
    RUNNABLE_STATES = (StatusChoices.QUEUED, StatusChoices.STARTED)
    INACTIVE_STATES = (StatusChoices.PAUSED, StatusChoices.SEALED)

    schedule_id: uuid.UUID | None

    persona_id: uuid.UUID | None
    schedule_id: uuid.UUID | None
    folder_id: uuid.UUID | None
    snapshot_set: "RelatedManager[Snapshot]"

    class Meta(
        ModelWithDeleteAfter.Meta,
        ModelWithOutputDir.Meta,
        ModelWithConfig.Meta,
        ModelWithHealthStats.Meta,
        ModelWithQueue.Meta,
    ):
        app_label = "crawls"
        verbose_name = "Crawl Job"
        verbose_name_plural = "Crawl Jobs"
        indexes = [
            models.Index(fields=["-created_at", "-retry_at", "-id"], name="crawl_admin_order_idx"),
            models.Index(fields=["status", "-modified_at"], name="crawl_progress_status_idx"),
        ]

    def __str__(self):
        first_url = next((line.strip() for line in (self.urls or "").splitlines() if line.strip() and not line.strip().startswith("#")), "")
        # Show last 8 digits of UUID and more of the URL
        short_id = str(self.id)[-8:]
        return f"[...{short_id}] {first_url[:120]}"

    def get_delete_after_config_value(self):
        from archivebox.config.common import resolve_delete_after_config_value

        return resolve_delete_after_config_value(self.config)

    def pause(self, *, save: bool = True) -> bool:
        paused = super().pause(save=save)
        if paused and save and self.pk:
            from archivebox.core.models import Snapshot

            # DELETING tells the runner to terminate an active writer.
            # Overwriting it with PAUSED would let that writer finish.
            # Match resume's single guarded write. Saving and refreshing each
            # child holds the scheduler lock for thousands of round trips.
            self.snapshot_set.filter(status__in=Snapshot.RUNNABLE_STATES).update(
                status=Snapshot.StatusChoices.PAUSED,
                retry_at=RETRY_AT_MAX,
                modified_at=timezone.now(),
            )
        return paused

    def pause_for_limit(self, *, unstarted: "Snapshot | None" = None) -> None:
        from archivebox.core.models import Snapshot

        # A budget stops admission. Other STARTED captures still own their
        # leases and must finish publishing. The single-snapshot runner may
        # already have claimed the URL it is about to skip.
        pending = Q(status=Snapshot.StatusChoices.QUEUED)
        if unstarted is not None and unstarted.status == Snapshot.StatusChoices.STARTED:
            pending |= Q(pk=unstarted.pk, status=Snapshot.StatusChoices.STARTED, retry_at=unstarted.retry_at)

        # Match resume's two scheduler writes. Crossing the limit on the
        # very last capture leaves nothing to resume, so allow normal sealing.
        now = timezone.now()
        with transaction.atomic():
            if Snapshot.objects.filter(pending, crawl_id=self.pk).update(
                status=Snapshot.StatusChoices.PAUSED,
                retry_at=RETRY_AT_MAX,
                modified_at=now,
            ):
                type(self).objects.filter(pk=self.pk, status__in=self.RUNNABLE_STATES).update(
                    status=self.StatusChoices.PAUSED,
                    retry_at=RETRY_AT_MAX,
                    modified_at=now,
                )

    def requeue_for_snapshot(self, *, when: datetime) -> None:
        # Scheduling a child must wake a stopped crawl without restarting
        # an active one or replacing a newer owner's lease.
        status = self.StatusChoices.STARTED if self.status == self.StatusChoices.STARTED else self.StatusChoices.QUEUED
        self.update_and_requeue(status=status, retry_at=when)

    def start_now(self) -> bool:
        """Give a queued crawl the same priority as a new submission."""
        from archivebox.core.models import Snapshot

        # The runner compares parent deadlines for unparsed submissions and
        # child deadlines for parsed ones. Promote just one pending child so
        # even a large import needs only two writes. Leave claims to the runner.
        queued = self.snapshot_set.filter(status=Snapshot.StatusChoices.QUEUED)
        pending = queued.order_by("depth", "created_at", "pk").values("pk", "retry_at").first()
        now = timezone.now()
        with transaction.atomic():
            if not self.safe_update({"retry_at": now}, extra_filter={"status": self.StatusChoices.QUEUED, "retry_at": self.retry_at}):
                return False
            if pending:
                queued.filter(**pending).update(retry_at=now, modified_at=now)
        return True

    def resume(self, *, when=None, save: bool = True) -> bool:
        if not save:
            return super().resume(when=when, save=False)
        resume_at = when or timezone.now()
        # Parent eligibility and interrupted-child restarts form one scheduling
        # transition. No hooks or filesystem work belongs in this transaction.
        with transaction.atomic():
            resumed = super().resume(when=resume_at)
            if resumed and self.pk:
                from archivebox.core.models import Snapshot

                Snapshot.objects.filter(crawl_id=self.pk).resume_paused(when=resume_at, modified_at=timezone.now())
        return resumed

    def capture_processes(self):
        """Collect this run's executors after writers stop, before losing the result links."""
        from archivebox.machine.models import Process

        # ArchiveResult.process points *to* Process. Many hooks (including
        # CrawlSetup) never have a result, and binary setup has no ConfigSet.
        executions = Process.objects.filter(process_type__in=(Process.TypeChoices.HOOK, Process.TypeChoices.BINARY))
        ids = set(executions.filter(archiveresult__snapshot__crawl=self).values_list("pk", flat=True))
        # The config_set index cannot cover the alternative pwd matches.
        # Bound the combined lookup to processes created since submission.
        owned = Q(config_set_id__in=self.config_sets())
        for directory in self.output_dir_candidates:
            # Match the UUID component on other collection mounts too.
            owned |= Q(pwd__endswith=f"/{directory.name}") | Q(pwd__contains=f"/{directory.name}/")
        ids.update(executions.filter(owned, created_at__gte=self.created_at).values_list("pk", flat=True))
        children = ids
        while children:
            children = set(executions.filter(parent_id__in=children).values_list("pk", flat=True)) - ids
            ids.update(children)
        return executions.filter(pk__in=ids).only("pk")

    @classmethod
    def delete_selected(cls, queryset: models.QuerySet["Crawl"]) -> tuple[int, dict[str, int]]:
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        # Lock only the authorized selection in a stable order. The runner
        # must not claim an idle sibling while we wait for an active writer.
        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            selected = cls.objects.filter(pk__in=queryset.order_by().values("pk"))
            ids = list(selected.order_by("pk").select_for_update().values_list("pk", flat=True))
            selected = cls.objects.filter(pk__in=ids)
            active = list(selected.active_for_delete().only("pk"))
            total, counts = selected.exclude(pk__in=[crawl.pk for crawl in active]).delete()

        # The runner must see cancellation before we wait for its lease.
        for crawl in active:
            crawl.stop_for_delete()
            deleted, details = crawl.delete()
            total += deleted
            for label, count in details.items():
                counts[label] = counts.get(label, 0) + count
        return total, counts

    def stop_for_delete(self) -> int:
        from django.db import connections
        from archivebox.core.models import Snapshot
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        if connections["default"].in_atomic_block:
            raise RuntimeError("Crawl cancellation must commit before waiting for active writers")
        crawl_id_str = str(self.pk)
        # request_delete reads folder membership before its UPDATE. Reserve the
        # SQLite writer first so a concurrent runner can't invalidate that read.
        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            # The runner must stop these output writers before normal cancellation
            # cleanup, or DELETE waits for their graceful shutdown under the crawl lock.
            snapshots = Snapshot.objects.filter(crawl_id=self.pk)
            snapshots.filter(status=Snapshot.StatusChoices.STARTED).request_delete()
            # Include requests already pending when the worker starts draining.
            requested = snapshots.filter(status=Snapshot.DELETING_STATE).count()
            self.cancel()

        from archivebox.crawls.locks import crawl_lifecycle_lock
        from archivebox.workers.runner import run_pending_crawls

        with crawl_lifecycle_lock(crawl_id_str):
            # Cancellation still needs to settle open children, but a sealed
            # child awaiting a plugin retry is already safe to remove.
            run_pending_crawls(crawl_id=crawl_id_str, daemon=False, skip_sealed_snapshot_maintenance=True)
        return requested

    def delete(self, using=None, keep_parents=False):
        from django.db import connections, router
        from django.db.models.deletion import Collector
        from archivebox.core.models import ArchiveResult
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        using = using or router.db_for_write(type(self), instance=self)
        connection = connections[using]
        if connection.in_atomic_block or self.pk is None:
            return super().delete(using=using, keep_parents=keep_parents)
        collector = Collector(using=using, origin=self)
        # Django indexes this list positionally. Its stub also requires a keyword index.
        collector.collect(cast("_IndexableCollection[models.Model | None]", [self]), keep_parents=keep_parents)
        prepared = []
        try:
            # Resolving an archive path can touch remote storage. Preserve the
            # existing containment check before opening the delete transaction.
            for _model, obj in collector.instances_with_model():
                if isinstance(obj, ModelWithOutputDir):
                    # The snapshot owns its entire plugin tree. Looking it up
                    # again per result is expensive and races runner cleanup.
                    if isinstance(obj, ArchiveResult):
                        obj._prepared_delete_paths = ()
                    else:
                        obj._prepared_delete_paths = obj.validate_output_paths_for_delete(obj.output_paths_for_delete())
                    prepared.append(obj)
            # Signals read inside the collector's transaction before its first
            # UPDATE. SQLite cannot upgrade that snapshot after another commit.
            with sqlite_immediate_transaction_mode(using):
                return collector.delete()
        finally:
            for obj in prepared:
                del obj._prepared_delete_paths

    setattr(delete, "alters_data", True)

    def cancel(self) -> None:
        from archivebox.core.models import Snapshot

        now = timezone.now()
        Snapshot.objects.filter(crawl_id=self.pk).schedule_for_sealing(when=now)
        # User-initiated cancellation may come from an admin/API request while
        # the runner owns the crawl lease. This is intentionally a plain
        # conditional UPDATE instead of CAS: cancellation is an idempotent user
        # command, not a stale iterator write. Keep it to a tight scheduler row
        # update and let the runner claim the SEALED+due row for cleanup hooks.
        type(self).objects.filter(pk=self.pk).exclude(status=self.StatusChoices.SEALED).update(
            status=self.StatusChoices.SEALED,
            retry_at=now,
            modified_at=now,
        )
        self.status = self.StatusChoices.SEALED
        self.retry_at = now

    @classmethod
    def missing_delete_at_candidates(cls):
        return cls.objects.filter(delete_at__isnull=True, config__has_key="DELETE_AFTER").only("id", "created_at", "delete_at", "config")

    def save(self, *args, update_existing_snapshots=True, config_overrides=None, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.folder_id and (self._state.adding or update_fields is None or {"folder", "folder_id"}.intersection(update_fields)):
            from archivebox.core.models import Folder

            self.folder_id = Folder.destination(self.folder_id)
        if update_fields is None or "label" in update_fields:
            self.label = sanitize_html_text(self.label).strip()
        if update_fields is None or "notes" in update_fields:
            self.notes = sanitize_html_text(self.notes)
        if update_fields is None or "tags_str" in update_fields:
            # These are defaults for future snapshots. Existing captures keep
            # their own tags; bulk admin actions handle explicit retroactive edits.
            self.tags_str = ",".join(self.parse_tag_names(self.tags_str or ""))
        old_crawl = type(self).objects.filter(pk=self.pk).first() if self.pk else None

        from archivebox.config.common import host_config_keys, ArchiveBoxConfig, build_crawl_config_snapshot

        config = dict(self.config or {})
        is_new = self._state.adding or old_crawl is None
        persona = self.persona if self.persona_id else None
        if self._state.adding or old_crawl is None:
            if config_overrides is None and (config or persona):
                config_overrides = config
            config = build_crawl_config_snapshot(persona=persona, overrides=config)
        else:
            config = {
                key: value
                for key, value in config.items()
                if key.upper() not in host_config_keys() and ArchiveBoxConfig._scope_by_key().get(key) != "server"
            }
            # Keep inert legacy settings in persisted rows without accepting edits.
            config.update({key: value for key, value in (old_crawl.config or {}).items() if key.upper() in host_config_keys()})
        if str(config.get("PERMISSIONS") or "").strip().lower() not in PERMISSIONS_VALUES:
            from archivebox.config.common import get_config

            config["PERMISSIONS"] = normalize_permissions(get_config(persona=persona, include_machine=True).PERMISSIONS)
        if "CRAWL_MAX_CONCURRENT_SNAPSHOTS" in config:
            raw_concurrency = config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]
            if raw_concurrency in (None, ""):
                config.pop("CRAWL_MAX_CONCURRENT_SNAPSHOTS", None)
            else:
                config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] = max(0, int(raw_concurrency))

        if config != (self.config or {}):
            self.config = config
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = tuple(dict.fromkeys([*update_fields, "config"]))

        if old_crawl and config_overrides is None and update_fields is None and config != old_crawl.config:
            from archivebox.machine.models import ConfigSet

            # Admin saves a full form. Only edits should survive a restart.
            # BEFORE_QUEUE writes individual fields for this attempt and
            # must be re-evaluated against the next persona.
            config_overrides = {**old_crawl.config_overrides(), **ConfigSet.overrides(config, old_crawl.config or {})}

        change_owner = (
            old_crawl is not None
            and old_crawl.created_by_id != self.created_by_id
            and (update_fields is None or not {"created_by", "created_by_id"}.isdisjoint(update_fields))
        )
        if change_owner or config_overrides is not None:
            from archivebox.misc.db import sqlite_immediate_transaction_mode

            # Publish both rows together. Save signals read before INSERT,
            # so concurrent shares cannot safely upgrade a deferred SQLite
            # transaction. Keep config resolution outside the two writes.
            using = kwargs.get("using") or "default"
            with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using, savepoint=False):
                if change_owner and old_crawl is not None:
                    from archivebox.workers.filesystem_background_jobs import queue_owner_changes

                    queue_owner_changes(type(self).objects.filter(pk=self.pk), "created_by", self.created_by_id)
                    self.created_by_id = old_crawl.created_by_id
                super().save(*args, **kwargs)
                if config_overrides is not None:
                    self.record_config_overrides(config_overrides)
        else:
            super().save(*args, **kwargs)
        if is_new and self.status == self.StatusChoices.QUEUED:
            from archivebox.misc.db import notify_db_change

            # The row is durable work. A missed wakeup must not fail Add.
            transaction.on_commit(lambda: notify_db_change("archivebox_crawl_queued"), robust=True)
        old_permissions = getattr(old_crawl, "permissions", None)
        # Generated columns on an existing instance can still hold the old
        # value until refresh_from_db. Use the config that was just written.
        new_permissions = config["PERMISSIONS"]
        if (
            update_existing_snapshots
            and old_crawl is not None
            and (update_fields is None or "config" in update_fields)
            and old_permissions != new_permissions
        ):
            transaction.on_commit(lambda: self.update_child_snapshot_permissions(old_permissions, new_permissions))

    def update_child_snapshot_permissions(self, old_permissions: str | None, new_permissions: str | None) -> int:
        from archivebox.core.models import Snapshot

        # Only children that inherited the old setting should follow the crawl.
        children = Snapshot.objects.filter(crawl_id=self.pk).filter(Q(permissions=old_permissions) | Q(permissions__isnull=True))
        return children.update_snapshot_permissions(normalize_permissions(new_permissions))

    def config_sets(self):
        from django.contrib.contenttypes.models import ContentType
        from archivebox.machine.models import ConfigSet

        return ConfigSet.objects.filter(
            created_from_type=ContentType.objects.get_for_model(self),
            created_from_id=str(self.pk),
        ).order_by("-created_at", "-pk")

    def record_config_overrides(self, overrides):
        from archivebox.config.common import normalize_runtime_config
        from archivebox.plugins.discovery import plugins
        from archivebox.machine.models import ConfigSet

        # The runner's ConfigSet is written too late for an immediate edit
        # and goes away with the captures. Keep the caller's choices, even
        # when empty or equal to defaults. Never persist execution secrets.
        inputs = normalize_runtime_config(overrides)
        config = self.config or {}
        choices = {key: inputs[key] for key in inputs.keys() & config.keys()}
        if "PLUGINS" in config and plugins.explicit_enabled_keys(inputs):
            choices["PLUGINS"] = config["PLUGINS"]
        ConfigSet.objects.create(created_from=self, created_from_label="Crawl", config=choices)

    def config_overrides(self) -> dict[str, Any]:
        """Recover the settings to carry forward when rebuilding this crawl."""
        from archivebox.config.common import build_crawl_config_snapshot
        from archivebox.machine.models import ConfigSet

        inputs = self.config_sets().filter(created_from_label="Crawl").first()
        if inputs:
            return inputs.config

        # Older crawls only stored the resolved values. Preserve differences
        # from the old persona rather than discarding custom limits or filters.
        return ConfigSet.overrides(self.config or {}, build_crawl_config_snapshot(persona=self.persona))

    def crawl_taken_over(self):
        from archivebox.machine.models import Process
        from archivebox.storage.cleanup import destination

        # Each runner records Crawl.config before starting its setup hooks. The
        # live Process claim is gone by upload time, but these rows still identify
        # the attempts that wrote separate crawl logs under the same archive key.
        attempts = self.config_sets().filter(created_from_label="Crawl.config")
        latest = attempts.values_list("process__machine_id", "process__machine__config___ARCHIVE_STORAGE_WORKER").first()
        machine_id = Process.current().machine_id
        if not latest or latest[0] == machine_id or latest[1] != destination():
            return False
        # Imported or moved files may be the only copy. Require evidence that
        # this machine ran an earlier attempt before leaving its log local.
        return attempts.filter(process__machine_id=machine_id).exists()

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_crawl", args=[self.id]))

    @staticmethod
    def parse_tag_names(tags: Iterable[str] | str, *, pattern: str = r",") -> list[str]:
        from archivebox.core.models import Tag

        raw_tags = re.split(pattern, tags) if isinstance(tags, str) else tags
        tag_names: list[str] = []
        seen: set[str] = set()
        for raw_tag in raw_tags:
            tag_name = Tag.normalize_name(raw_tag)
            if not tag_name:
                continue
            lowered = tag_name.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            tag_names.append(tag_name)
        return tag_names

    def current_tag_names(self, *, for_update: bool = False) -> list[str]:
        if self.pk:
            crawls = type(self).objects.filter(pk=self.pk)
            if for_update:
                # PostgreSQL's foreign-key lock does not conflict with a
                # tags_str update. The defaults must be read in its write order.
                crawls = crawls.select_for_update(no_key=True)
            current_tags_str = crawls.values_list("tags_str", flat=True).first()
            if current_tags_str is not None:
                self.tags_str = current_tags_str
        return self.parse_tag_names(self.tags_str or "")

    def to_json(self) -> dict:
        """
        Convert Crawl model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION
        from archivebox.config.common import redact_sensitive_config

        return {
            "type": "Crawl",
            "folder_id": str(self.folder_id) if self.folder_id else None,
            "folder_name": self.folder.name if self.folder_id else None,
            "persona_id": str(self.persona_id) if self.persona_id else None,
            "persona_name": self.persona.name if self.persona_id else None,
            "created_by_id": self.created_by_id,
            "schema_version": VERSION,
            "id": str(self.id),
            "urls": self.urls,
            "status": self.status,
            "max_depth": self.max_depth,
            "config": redact_sensitive_config(self.config),
            "tags_str": self.tags_str,
            "label": self.label,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "modified_at": self.modified_at.isoformat() if self.modified_at else None,
            "created_by": self.created_by.username,
        }

    @staticmethod
    def from_json(record: dict, overrides: dict | None = None):
        """
        Create or get a Crawl from a JSON dict.

        Args:
            record: Dict with 'urls' (required), optional 'max_depth', 'tags_str', 'label'
            overrides: Dict of field overrides (e.g., created_by_id)

        Returns:
            Crawl instance or None if invalid
        """
        from django.utils import timezone

        overrides = overrides or {}

        # Check if crawl already exists by ID
        crawl_id = record.get("id")
        if crawl_id:
            try:
                return Crawl.objects.get(id=crawl_id)
            except Crawl.DoesNotExist:
                pass

        # Get URLs - can be string (newline-separated) or from 'url' field
        urls = record.get("urls", "")
        if not urls and record.get("url"):
            urls = record["url"]

        if not urls:
            return None

        # Create new crawl (status stays QUEUED, not started)
        for key in ("folder_id", "persona_id"):
            if key in record and key not in overrides:
                overrides[key] = record[key]
        crawl = Crawl.objects.create(
            urls=urls,
            max_depth=record.get("max_depth", record.get("depth", 0)),
            config=record.get("config") or {},
            tags_str=record.get("tags_str", record.get("tags", "")),
            label=record.get("label", ""),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=timezone.now(),
            **overrides,
        )
        return crawl

    @classmethod
    def output_dir_for(cls, crawl_id: uuid.UUID | str, created_at: datetime, username: str, urls: str) -> Path:
        """Compute the crawl directory from a model or a progress query's projected fields."""
        from archivebox.config import CONSTANTS
        from archivebox.core.models import Snapshot

        date_str = created_at.strftime("%Y%m%d")
        first_url = next((url for _raw_line, url in cls.iter_url_lines(urls) if url), "")
        domain = Snapshot.extract_domain_from_url(first_url) if first_url else "unknown"

        return CONSTANTS.USERS_DIR / username / CONSTANTS.CRAWLS_DIR_NAME / date_str / domain / str(compact_uuid(crawl_id))

    @property
    def output_dir_candidates(self) -> tuple[Path, Path]:
        """Current and legacy hyphenated output dirs, computed without touching storage."""
        output_dir = self.output_dir_for(self.id, self.created_at, self.created_by.username, self.urls)
        return output_dir, output_dir.with_name(str(uuid.UUID(str(self.id))))

    @property
    def output_dir(self) -> Path:
        # WHY: derived from DB fields only. Request handlers (e.g. the crawl
        # changelist's stop-reason column) read this per row, and archive
        # storage may be a remote FUSE mount where each exists() probe is a
        # network round trip. Legacy hyphenated dirs are linked into place by
        # the orchestrator / `archivebox update --rescan --migrate-only` via
        # migrate_legacy_output_dir(), so nothing else needs to look for them.
        return self.output_dir_candidates[0]

    def output_paths_for_delete(self) -> tuple[Path, ...]:
        # The compact name can be an alias; unlinking it alone leaves the
        # historical crawl's files. Enumerate both names without following it.
        return self.output_dir_candidates

    def migrate_legacy_output_dir(self) -> bool:
        """Expose a legacy crawl under its canonical name without moving its tree.

        A directory rename on object storage copies every descendant. Snapshot
        maintenance must not relocate unrelated captures in a historical crawl.
        Both names have the same parent, so existing relative links stay valid.
        """
        from archivebox.config.constants import CONSTANTS
        from archivebox.misc.archive_ownership import archive_path_owner

        output_dir, hyphen_dir = self.output_dir_candidates
        # is_dir() first: it is the only check made for an already-canonical crawl.
        if not hyphen_dir.is_dir() or hyphen_dir.is_symlink() or output_dir.exists():
            return False
        try:
            users = CONSTANTS.USERS_DIR
            username = self.created_by.username
            if (
                archive_path_owner(users, output_dir) != username
                or archive_path_owner(users.resolve(), hyphen_dir.resolve(strict=True)) != username
            ):
                return False
            output_dir.symlink_to(hyphen_dir.name, target_is_directory=True)
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    def direct_urls(self, parser_name: str) -> list[str]:
        """Only plain submissions can be queued without running an importer."""
        if parser_name not in {"auto", "url_list"}:
            return []
        try:
            lines = (line.strip() for line in (self.urls or "").splitlines())
            return [validate_url(line) for line in lines if line and not line.startswith("#")]
        except ValueError:
            return []

    def get_urls_list(self) -> list[str]:
        """Get list of URLs from urls field, filtering out comments and empty lines."""
        if not self.urls:
            return []
        return [url for _raw_line, url in self._iter_url_lines() if url]

    def get_current_config(self, *, refresh: bool = False, snapshot=None) -> dict[str, Any]:
        if refresh and self.pk:
            config = type(self).objects.filter(pk=self.pk).values_list("config", flat=True).first()
            if config is not None:
                self.config = config
        from archivebox.config.common import _environment_config
        from archivebox.config.schema import ArchivingConfig

        config = dict(self.config or {})
        if snapshot is not None and snapshot.config:
            config.update(snapshot.config)
        # URL admission also runs before a worker has built the full hook
        # config. Apply the same environment here, without storing the host's
        # settings in the shared rows or treating the string "false" as true.
        env = _environment_config()
        if env.keys() & ArchivingConfig.model_fields.keys():
            config.update(ArchivingConfig.model_validate(env).model_dump(exclude_unset=True, mode="json"))
        return config

    def get_url_allowlist(self, *, use_effective_config: bool = False, snapshot=None) -> list[str]:
        config = self.get_current_config(refresh=use_effective_config, snapshot=snapshot)
        return split_filter_patterns(config.get("URL_ALLOWLIST", ""))

    def get_url_denylist(self, *, use_effective_config: bool = False, snapshot=None) -> list[str]:
        config = self.get_current_config(refresh=use_effective_config, snapshot=snapshot)
        if use_effective_config:
            return self.effective_url_denylist(config)
        return split_filter_patterns(config.get("URL_DENYLIST", ""))

    @staticmethod
    def effective_url_denylist(config, *, depth: int = 0) -> list[str]:
        from archivebox.config.schema import ArchivingConfig

        # Keep inherited exclusions separate from the editable crawl list.
        # Older crawls predate the frozen key. An explicit empty value clears it.
        defaults = config.get("DEFAULT_URL_DENYLIST", ArchivingConfig.model_fields["DEFAULT_URL_DENYLIST"].default)
        patterns = split_filter_patterns(defaults) + split_filter_patterns(config.get("URL_DENYLIST", ""))
        # A link excluded during discovery can still be an explicit seed.
        if depth > 0:
            discovered = config.get("DISCOVERED_URL_DENYLIST", ArchivingConfig.model_fields["DISCOVERED_URL_DENYLIST"].default)
            patterns.extend(split_filter_patterns(discovered))
        return patterns

    def url_passes_filters(self, url: str, *, depth: int = 0, snapshot=None, use_effective_config: bool = True) -> bool:
        config = self.get_current_config(refresh=use_effective_config, snapshot=snapshot)
        allowlist = split_filter_patterns(config.get("URL_ALLOWLIST", ""))
        denylist = self.effective_url_denylist(config, depth=depth)
        return self.url_passes_compiled_filters(url, allowlist=allowlist, denylist=denylist)

    @staticmethod
    def url_passes_compiled_filters(url: str, *, allowlist: list[str], denylist: list[str]) -> bool:
        return url_passes_compiled_filters(
            url,
            allowlist=allowlist,
            denylist=denylist,
            presets=url_presets()["urlPresets"],
            normalize_host=normalize_preset_host,
        )

    def set_url_filters(self, allowlist, denylist) -> None:
        config = dict(self.config or {})
        allow_patterns = split_filter_patterns(allowlist)
        deny_patterns = split_filter_patterns(denylist)

        if allow_patterns:
            config["URL_ALLOWLIST"] = "\n".join(allow_patterns)
        else:
            config.pop("URL_ALLOWLIST", None)

        if deny_patterns:
            config["URL_DENYLIST"] = "\n".join(deny_patterns)
        else:
            config.pop("URL_DENYLIST", None)

        self.config = config

    def apply_crawl_config_filters(self) -> dict[str, int]:
        from archivebox.core.models import Snapshot

        removed_urls = self.prune_urls(
            lambda url: not self.url_passes_filters(url, use_effective_config=False),
        )

        filtered_snapshots = [
            snapshot
            for snapshot in self.snapshot_set.filter(
                status__in=[
                    Snapshot.StatusChoices.QUEUED,
                    Snapshot.StatusChoices.STARTED,
                    Snapshot.StatusChoices.PAUSED,
                ],
            ).only("pk", "url", "status")
            if not self.url_passes_filters(snapshot.url, snapshot=snapshot, use_effective_config=False)
        ]

        deleted_snapshots = 0
        if filtered_snapshots:
            # Snapshot.delete owns stopping active writers before removing their files.
            filtered_snapshot_ids = [snapshot.pk for snapshot in filtered_snapshots]
            deleted_snapshots, _ = self.snapshot_set.filter(pk__in=filtered_snapshot_ids).delete()

        return {
            "removed_urls": len(removed_urls),
            "deleted_snapshots": deleted_snapshots,
        }

    def _iter_url_lines(self) -> Iterator[tuple[str, str]]:
        return self.iter_url_lines(self.urls)

    @staticmethod
    def iter_url_lines(urls: str) -> Iterator[tuple[str, str]]:
        # Keep splitlines() boundaries without allocating every line. Each
        # snapshot migration needs just the first URL for its crawl path.
        for match in re.finditer(r"[^\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+", urls or ""):
            raw_line = match.group()
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                yield (raw_line.rstrip(), "")
                continue
            try:
                entry = json.loads(stripped)
                # Crawl.urls accepts plain lines and JSONL URL records. Other
                # valid JSON values, e.g. a quoted string from hostile input,
                # are not records and must stay inert text instead of raising
                # during later Snapshot.save() bookkeeping.
                if isinstance(entry, dict):
                    yield (raw_line.rstrip(), str(entry.get("url", "") or "").strip())
                else:
                    yield (raw_line.rstrip(), stripped)
            except json.JSONDecodeError:
                yield (raw_line.rstrip(), stripped)

    def count_urls_for_limit(self, *, limit: int | None = None) -> int:
        """
        Count unique URLs already queued or snapshotted for this crawl, up to limit.

        max_urls is a crawl-wide cap on snapshots, so direct URL entries and
        recursively discovered snapshots both have to consume the same budget.
        """
        if limit is not None and limit <= 0:
            return 0
        # Limit checks do not need to retain the rest of a large backlog once
        # the budget is exhausted. Count IRI/URI spellings of one URL once.
        urls: set[str] = set()
        chunk_size = min(limit, 500) if limit is not None else 500
        for url in self.snapshot_set.values_list("url", flat=True).iterator(chunk_size=chunk_size):
            urls.add(iri_to_uri(url))
            if limit is not None and len(urls) == limit:
                return limit
        for _raw_line, raw_url in self._iter_url_lines():
            try:
                urls.add(iri_to_uri(validate_url(str(raw_url or "").strip())))
            except ValueError:
                continue
            if limit is not None and len(urls) == limit:
                return limit
        return len(urls)

    def remaining_url_capacity(self) -> int | None:
        max_urls = int(self._config_value(self.get_current_config(refresh=True), "CRAWL_MAX_URLS", 0) or 0)
        if max_urls <= 0:
            return None
        return max(max_urls - self.count_urls_for_limit(limit=max_urls), 0)

    def has_remaining_url_capacity(self) -> bool:
        remaining = self.remaining_url_capacity()
        return remaining is None or remaining > 0

    def remaining_snapshot_capacity(self) -> int | None:
        max_urls = int(self._config_value(self.get_current_config(refresh=True), "CRAWL_MAX_URLS", 0) or 0)
        if max_urls <= 0:
            return None
        return max(max_urls - self.snapshot_set.count(), 0)

    def has_remaining_snapshot_capacity(self) -> bool:
        remaining = self.remaining_snapshot_capacity()
        return remaining is None or remaining > 0

    def prune_urls(self, predicate) -> list[str]:
        kept_lines: list[str] = []
        removed_urls: list[str] = []

        for raw_line, url in self._iter_url_lines():
            if not url:
                kept_lines.append(raw_line)
                continue
            if predicate(url):
                removed_urls.append(url)
                continue
            kept_lines.append(raw_line)

        next_urls = "\n".join(kept_lines)
        if next_urls != (self.urls or ""):
            self.urls = next_urls
            self.save(update_fields=["urls", "modified_at"])
        return removed_urls

    def prune_url(self, url: str) -> int:
        target = (url or "").strip()
        removed = self.prune_urls(lambda candidate: candidate == target)
        return len(removed)

    def exclude_domain(self, domain: str) -> dict[str, int | str | bool]:
        normalized_domain = normalize_domain(domain)
        if not normalized_domain:
            return {
                "domain": "",
                "created": False,
                "removed_urls": 0,
                "deleted_snapshots": 0,
            }

        domains = self.get_url_denylist(use_effective_config=False)
        created = normalized_domain not in domains
        if created:
            domains.append(normalized_domain)
            self.set_url_filters(
                self.get_url_allowlist(use_effective_config=False),
                domains,
            )
            self.save(update_fields=["config", "modified_at"])

        filter_result = self.apply_crawl_config_filters()

        return {
            "domain": normalized_domain,
            "created": created,
            "removed_urls": filter_result["removed_urls"],
            "deleted_snapshots": filter_result["deleted_snapshots"],
        }

    def resolve_persona(self):
        from archivebox.personas.models import Persona

        if self.persona_id:
            return Persona.objects.filter(id=self.persona_id).first()

        return None

    @staticmethod
    def _config_value(config: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
        if isinstance(config, Mapping):
            return config.get(key, default)
        return config[key] if key in config else default

    @classmethod
    def create_scheduler_row(cls, **kwargs) -> "Crawl":
        from archivebox.base_models.models import normalize_config_json_values
        from archivebox.config.common import build_crawl_config_snapshot

        now = timezone.now()
        kwargs.setdefault("created_at", now)
        kwargs.setdefault("modified_at", now)
        config = normalize_config_json_values(kwargs.get("config") or {})
        persona = kwargs.get("persona")
        if persona is None and kwargs.get("persona_id"):
            from archivebox.personas.models import Persona

            persona = Persona.objects.filter(pk=kwargs["persona_id"]).first()
        kwargs["config"] = build_crawl_config_snapshot(persona=persona, overrides=config)
        crawl = cls(**kwargs)
        if crawl.delete_at is None:
            crawl.set_delete_at_from_config()
        cls.objects.bulk_create([crawl])
        return crawl

    def _crawl_output_size_from_results(self) -> int:
        from itertools import groupby

        from archivebox.core.models import ArchiveResult, Snapshot

        # Active captures add per-hook deltas before their manifests have
        # been reconciled. A temporary double count must not seal queued URLs.
        # Keep the normal budget check cheap; this runs only at a size crossing.
        total = self.snapshot_set.order_by().values("crawl_id").annotate(total=models.Sum("output_size")).values("total")
        rows = (
            type(self)
            .objects.filter(pk=self.pk)
            .alias(
                unreconciled=models.FilteredRelation(
                    "snapshot_set",
                    condition=Q(snapshot_set__output_size__gt=0)
                    & ~Q(snapshot_set__status=Snapshot.StatusChoices.SEALED, snapshot_set__retry_at__isnull=True),
                ),
                result=models.FilteredRelation(
                    "unreconciled__archiveresult",
                    condition=Q(unreconciled__archiveresult__output_size__gt=0),
                ),
            )
            .annotate(crawl_output_size=models.Subquery(total))
            .values_list(
                "unreconciled__pk",
                "unreconciled__output_size",
                "crawl_output_size",
                "result__pk",
                "result__modified_at",
                "result__plugin",
                "result__output_files",
                "result__output_size",
            )
            .order_by("unreconciled__pk", "result__pk")
            .iterator()
        )
        # Read membership, the stored aggregate, and candidate manifests from
        # one database snapshot; another worker may finish during this check.
        size = correction = 0
        for snapshot_id, group in groupby(rows, key=lambda row: row[0]):
            recorded = []
            snapshot_size = 0
            for _, snapshot_size, crawl_output_size, result_id, modified_at, plugin, output_files, output_size in group:
                size = crawl_output_size or 0
                if result_id is not None:
                    recorded.append(
                        ArchiveResult(
                            pk=result_id,
                            modified_at=modified_at,
                            plugin=plugin,
                            output_files=output_files,
                            output_size=output_size,
                        ),
                    )
            if snapshot_id is not None and recorded:
                files, unattributed = ArchiveResult.recorded_output_sizes(recorded)
                correction += sum(files.values()) + unattributed - snapshot_size
        return size + correction

    def limit_stop_reason(
        self,
        *,
        config: Mapping[str, Any] | Any | None = None,
        output_dir: Path | None = None,
        num_snapshots: int | None = None,
        first_snapshot_at: datetime | None = None,
        total_output_size: int | None = None,
        verify_output_size: bool = False,
        check_url_limit: bool = True,
    ) -> str:
        from abx_dl.limits import parse_filesize_to_bytes

        if config is None:
            from archivebox.config.common import get_config

            config = get_config(crawl=self, include_machine=False)

        # The DB is the shared authority for workers and the UI. A second
        # ledger beside the artifacts can disagree after cancellation/retry and
        # would require filesystem access just to render a crawl's status.
        # Recompute against the current limits so increasing a cap permits work.
        timeout = int(self._config_value(config, "CRAWL_TIMEOUT", 0) or 0)
        if timeout:
            # Snapshot creation already supplies a durable crawl clock. Using
            # that existing fact avoids another timestamp to keep in sync and
            # survives cancellation, which deliberately removes unfinished
            # ArchiveResult rows while preserving the Snapshot for retry.
            # List views pass the values they already loaded for every row.
            if first_snapshot_at is None and num_snapshots != 0:
                first_snapshot_at = self.snapshot_set.aggregate(first=models.Min("created_at"))["first"]
            if first_snapshot_at and (timezone.now() - first_snapshot_at).total_seconds() >= timeout:
                return "crawl_timeout"
        max_size = parse_filesize_to_bytes(self._config_value(config, "CRAWL_MAX_SIZE", 0) or 0)
        if max_size:
            if total_output_size is None:
                total_output_size = self.snapshot_set.aggregate(total=models.Sum("output_size"))["total"] or 0
            if (total_output_size or 0) >= max_size and (not verify_output_size or self._crawl_output_size_from_results() >= max_size):
                return "crawl_max_size"

        # URL capacity controls adding new snapshots, never capturing those
        # already admitted. Recounting all URLs at both ends of each capture
        # makes a full import transfer its entire queue twice per URL.
        if not check_url_limit:
            return ""
        max_urls = int(self._config_value(config, "CRAWL_MAX_URLS", 0) or 0)
        if num_snapshots is None:
            num_snapshots = self.snapshot_set.count()
        if max_urls > 0 and num_snapshots >= max_urls and self.count_urls_for_limit(limit=max_urls) >= max_urls:
            return "crawl_max_urls"

        return ""

    def lifecycle_stop_reason(self, *, num_snapshots: int | None = None, num_sealed_snapshots: int | None = None) -> str:
        if self.is_paused:
            return "paused"

        if self.status != self.StatusChoices.SEALED:
            return ""

        if num_snapshots is None:
            num_snapshots = self.snapshot_set.count()
        if num_snapshots == 0:
            return "no_viable_urls"

        if num_sealed_snapshots is None:
            from archivebox.core.models import Snapshot

            num_sealed_snapshots = self.snapshot_set.filter(status=Snapshot.StatusChoices.SEALED).count()
        if num_sealed_snapshots >= num_snapshots:
            return "done"

        return ""

    def stop_reason(
        self,
        *,
        config: Mapping[str, Any] | Any | None = None,
        output_dir: Path | None = None,
        num_snapshots: int | None = None,
        num_sealed_snapshots: int | None = None,
        first_snapshot_at: datetime | None = None,
        total_output_size: int | None = None,
    ) -> str:
        return self.limit_stop_reason(
            config=config,
            output_dir=output_dir,
            num_snapshots=num_snapshots,
            first_snapshot_at=first_snapshot_at,
            total_output_size=total_output_size,
        ) or self.lifecycle_stop_reason(
            num_snapshots=num_snapshots,
            num_sealed_snapshots=num_sealed_snapshots,
        )

    def add_url(self, entry: dict) -> bool:
        """
        Add a URL to the crawl queue if not already present.

        Args:
            entry: dict with 'url', optional 'depth', 'title', 'timestamp', 'tags', 'via_snapshot', 'plugin'

        Returns:
            True if URL was added, False if skipped (duplicate or depth exceeded)
        """
        url = str(entry.get("url", "") or "").strip()
        if not url:
            return False
        try:
            url = validate_url(url)
        except ValueError:
            return False
        depth = entry.get("depth", 1)
        if not self.url_passes_filters(url, depth=depth):
            return False

        # Skip if depth exceeds max_depth
        if depth > self.max_depth:
            return False

        # Skip if already a Snapshot for this crawl (in any IRI/URI spelling)
        if self.snapshot_set.filter(url__in=equivalent_urls(url)).exists():
            return False

        # Check if already in urls (parse existing JSONL entries)
        existing_urls = {iri_to_uri(url) for _raw_line, url in self._iter_url_lines() if url}

        if iri_to_uri(url) in existing_urls:
            return False

        if not self.has_remaining_url_capacity():
            return False

        # Append as JSONL
        entry = {**entry, "url": url}
        jsonl_entry = json.dumps(entry)
        self.urls = (self.urls.rstrip() + "\n" + jsonl_entry).lstrip("\n")
        self.save(update_fields=["urls", "modified_at"])
        return True

    def create_snapshots_from_urls(self) -> list["Snapshot"]:
        """
        Create Snapshot objects for each URL in self.urls that doesn't already exist.

        Returns:
            List of newly created Snapshot objects
        """
        from archivebox.core.models import Snapshot, Tag
        from archivebox.config.common import get_config

        if self.status == self.StatusChoices.SEALED:
            return []
        created_snapshots = []
        tags_by_name: dict[str, Tag] = {}
        server_config = get_config()

        for line in self.urls.splitlines():
            if not line.strip():
                continue
            config = self.get_current_config(refresh=True)
            only_new_urls = bool(self._config_value(config, "ONLY_NEW", True))

            # Parse JSONL or plain URL
            try:
                entry = json.loads(line)
                snapshot_id = entry.get("id") or entry.get("snapshot_id")
                url = str(entry.get("url", "") or "").strip()
                depth = entry.get("depth", 0)
                title = entry.get("title")
                timestamp = entry.get("timestamp")
                tag_names = self.parse_tag_names(entry.get("tags", ""))
            except json.JSONDecodeError:
                snapshot_id = None
                url = line.strip()
                depth = 0
                title = None
                timestamp = None
                tag_names = []

            if not url:
                continue
            try:
                url = validate_url(url)
            except ValueError as err:
                print(f"[yellow][!] Skipping invalid snapshot URL: {url[:120]}... ({err})[/yellow]")
                continue
            if Snapshot.is_archivebox_internal_url(url, config=server_config):
                print(f"[yellow][!] Skipping internal ArchiveBox snapshot URL: {url}[/yellow]")
                continue
            if not self.url_passes_filters(url, depth=depth, use_effective_config=False):
                continue
            # Recurring discovery needs a fresh seed to find new links. ONLY_NEW
            # still deduplicates discovered children and ordinary adds.
            refresh_scheduled_seed = self.schedule_id is not None and self.max_depth > 0 and depth == 0
            # /über and /%C3%BCber are one URL: dedupe across both spellings.
            if only_new_urls and not refresh_scheduled_seed and Snapshot.objects.filter(url__in=equivalent_urls(url)).exists():
                continue

            # Skip if depth exceeds max_depth
            if depth > self.max_depth:
                continue

            # Stop creating new snapshots once the crawl-wide URL cap is reached.
            if not self.has_remaining_snapshot_capacity():
                break

            defaults = {
                "depth": depth,
                "title": title,
                "timestamp": timestamp or str(timezone.now().timestamp()),
                "status": Snapshot.INITIAL_STATE,
                "retry_at": timezone.now(),
                # Note: created_by removed in 0.9.0 - Snapshot inherits from Crawl
            }
            try:
                # Intentionally avoid get_or_create/update_or_create here:
                # Django wraps those helpers in atomic(), and Snapshot.save() schedules
                # filesystem/crawl maintenance callbacks. Keeping this as explicit
                # read-then-save lets SQLite commit each write immediately unless the
                # caller deliberately wrapped us in transaction.atomic().
                if snapshot_id:
                    snapshot = Snapshot.objects.filter(id=snapshot_id).first()
                    if snapshot:
                        created = False
                        for field, value in {
                            **defaults,
                            "url": url,
                            "crawl": self,
                        }.items():
                            setattr(snapshot, field, value)
                        snapshot.save(update_fields=["depth", "title", "timestamp", "status", "retry_at", "url", "crawl", "modified_at"])
                    else:
                        snapshot = Snapshot(id=snapshot_id, url=url, crawl=self, **defaults)
                        snapshot.save()
                        created = True
                else:
                    snapshot = Snapshot.objects.filter(url__in=equivalent_urls(url), crawl=self).first()
                    if snapshot:
                        created = False
                    else:
                        try:
                            snapshot = Snapshot(url=url, crawl=self, **defaults)
                            snapshot.save()
                            created = True
                        except IntegrityError:
                            snapshot = Snapshot.objects.get(url=url, crawl=self)
                            created = False
            except ValidationError as err:
                print(f"[yellow][!] Skipping blocked snapshot URL: {url} ({err})[/yellow]")
                continue

            if created:
                created_snapshots.append(snapshot)
            if tag_names:
                missing_names = [tag_name for tag_name in tag_names if tag_name not in tags_by_name]
                if missing_names:
                    tags_by_name.update({tag.name: tag for tag in Tag.objects.filter(name__in=missing_names)})
                    missing_tags = [Tag(name=tag_name) for tag_name in missing_names if tag_name not in tags_by_name]
                    if missing_tags:
                        # Create tag rows in bulk, then attach through the M2M
                        # relation without clearing any non-crawl snapshot tags.
                        Tag.objects.bulk_create(missing_tags, ignore_conflicts=True)
                        tags_by_name.update({tag.name: tag for tag in Tag.objects.filter(name__in=missing_names)})
                snapshot.add_tag_ids([tag.pk for tag_name in tag_names if (tag := tags_by_name.get(tag_name))])

            # Symlink creation touches the filesystem and can be slow on remote disks.
            # Defer it until after any active DB transaction commits so SQLite does
            # not hold a write lock while mkdir/symlink work runs.
            transaction.on_commit(lambda snapshot=snapshot: snapshot.ensure_crawl_symlink())

        return created_snapshots

    def create_discovered_snapshot(
        self,
        parent_snapshot,
        *,
        url: str,
        depth: int,
        title: str = "",
        tags: str = "",
        created_by_id: int | None = None,
    ):
        """Create one child snapshot if it passes crawl filters and limits."""
        snapshots = self.create_discovered_snapshots(
            parent_snapshot,
            [{"url": url, "title": title, "tags": tags}],
            depth=depth,
            created_by_id=created_by_id,
        )
        return snapshots[0] if snapshots else None

    def create_discovered_snapshots(
        self,
        parent_snapshot,
        records: Iterable[Mapping[str, Any]],
        *,
        depth: int,
        refresh_seeds: bool = False,
        retry_at: datetime | None = None,
        created_by_id: int | None = None,
    ) -> list["Snapshot"]:
        """Create child snapshots from discovered URL records after filtering and deduping once."""
        from archivebox.core.models import Snapshot, SnapshotTag, Tag
        from archivebox.config.common import get_config

        if self.status == self.StatusChoices.SEALED:
            return []

        if depth > self.max_depth:
            return []

        config = self.get_current_config(refresh=True, snapshot=parent_snapshot)
        server_config = get_config()
        allowlist = split_filter_patterns(config.get("URL_ALLOWLIST", ""))
        denylist = self.effective_url_denylist(config, depth=depth)
        tag_pattern = self._config_value(config, "TAG_SEPARATOR_PATTERN", r"[,]")

        def metadata_score(record: Mapping[str, Any]) -> int:
            # Multiple parsers can discover the same URL from one import root.
            # Keep the record with the richest user-facing metadata so generic
            # text/HTML extraction does not erase RSS/Netscape/JSON fields.
            return sum(bool(record.get(field)) for field in ("title", "bookmarked_at", "timestamp", "tags"))

        # Parser records and explicit seeds already have URL boundaries. Prose
        # cleanup here corrupts literal fragments, queries and trailing dots.
        deduped_records: dict[str, Mapping[str, Any]] = {}
        metadata_scores: dict[str, int] = {}
        # HTML parsers emit hrefs as written (/über) while Chrome reports them
        # encoded (/%C3%BCber); key by URI so both dedupe to the first spelling.
        url_for_uri: dict[str, str] = {}
        resource_urls: set[str] = set()
        parent_uri = iri_to_uri(parent_snapshot.url).partition("#")[0] if parent_snapshot and depth else None
        for record in records:
            url = str(record.get("url") or "").strip()
            if not url:
                continue
            try:
                url = validate_url(url)
            except ValueError as err:
                print(f"[yellow][!] Skipping invalid discovered snapshot URL: {url[:120]}... ({err})[/yellow]")
                continue
            if Snapshot.is_archivebox_internal_url(url, config=server_config):
                print(f"[yellow][!] Skipping internal ArchiveBox discovered snapshot URL: {url}[/yellow]")
                continue
            if self.url_passes_compiled_filters(url, allowlist=allowlist, denylist=denylist):
                uri = iri_to_uri(url)
                # A table of contents can consume the crawl budget by capturing
                # the parent once per heading. Keep explicit seeds, links into
                # other pages and hash routes such as #/path and #!state.
                if parent_uri and "#" in uri:
                    document, _, anchor = uri.partition("#")
                    if document == parent_uri and re.fullmatch(r"[\w.-]*", anchor):
                        continue
                url = url_for_uri.setdefault(uri, url)
                # A src can lack an extension. Another parser may see the same URL
                # as plain text, so honor the resource type regardless of read order.
                if depth and record.get("resourceType") in ("image", "script", "stylesheet", "font"):
                    resource_urls.add(url)
                    deduped_records.pop(url, None)
                    continue
                if url in resource_urls:
                    continue
                existing_record = deduped_records.get(url)
                score = metadata_score(record)
                if existing_record is not None:
                    preferred, other = (record, existing_record) if score > metadata_scores[url] else (existing_record, record)
                    merged = dict(preferred)
                    for field in ("title", "bookmarked_at", "timestamp"):
                        if not merged.get(field) and other.get(field):
                            merged[field] = other[field]
                    # Keep the richer record's conflicting fields, and retain
                    # complementary tags/metadata from the duplicate as well.
                    merged["tags"] = self.parse_tag_names(
                        self.parse_tag_names(preferred.get("tags") or [], pattern=tag_pattern)
                        + self.parse_tag_names(other.get("tags") or [], pattern=tag_pattern),
                    )
                    record = merged
                deduped_records[url] = record
                # Filling missing fields must not inflate an earlier record's
                # rank above a later, genuinely richer original parser record.
                metadata_scores[url] = max(score, metadata_scores.get(url, 0))

        if not deduped_records:
            return []

        lookup_urls = [variant for url in deduped_records for variant in equivalent_urls(url)]
        existing_in_crawl = {
            url_for_uri[iri_to_uri(snapshot.url)]: snapshot
            for snapshot in self.snapshot_set.prefetch_related("tags").filter(url__in=lookup_urls)
            if iri_to_uri(snapshot.url) in url_for_uri
        }
        for url, snapshot in existing_in_crawl.items():
            record = deduped_records[url]
            update_fields = []
            title = Snapshot._normalize_title_candidate(str(record.get("title") or "").strip()[:512], snapshot_url=url)
            if title and (not snapshot.title or len(title) > len(snapshot.title or "")):
                snapshot.title = title
                update_fields.append("title")
            bookmarked_at = None
            try:
                bookmarked_at = parse_date(record.get("bookmarked_at") or record.get("timestamp"))
            except (TypeError, ValueError, OSError):
                pass
            if bookmarked_at and snapshot.bookmarked_at != bookmarked_at:
                snapshot.bookmarked_at = bookmarked_at
                update_fields.append("bookmarked_at")
            if update_fields:
                snapshot.save(update_fields=[*update_fields, "modified_at"])
            tag_names = {
                *self.parse_tag_names(
                    record.get("tags") or [],
                    pattern=self._config_value(config, "TAG_SEPARATOR_PATTERN", r"[,]"),
                ),
            }
            if tag_names:
                tag_ids = [Tag.get_or_create_by_name(tag_name)[0].pk for tag_name in tag_names]
                snapshot.add_tag_ids(tag_ids)

        # Replacing a submission must capture its starting URLs even if a
        # different crawl has them. Discovered children still use ONLY_NEW.
        refresh_seeds = (refresh_seeds or (self.schedule_id is not None and self.max_depth > 0)) and parent_snapshot is None and depth == 0
        only_new_urls = bool(self._config_value(config, "ONLY_NEW", True)) and not refresh_seeds
        existing_scope = Snapshot.objects if only_new_urls else self.snapshot_set
        existing_uris = {iri_to_uri(url) for url in existing_scope.filter(url__in=lookup_urls).values_list("url", flat=True)}
        urls = [url for url in deduped_records.keys() if iri_to_uri(url) not in existing_uris]
        remaining = self.remaining_snapshot_capacity()
        if remaining is not None:
            urls = urls[:remaining]
        if not urls:
            return []

        now = timezone.now()
        snapshots = []
        for index, url in enumerate(urls):
            record = deduped_records[url]
            bookmarked_at = now
            try:
                bookmarked_at = parse_date(record.get("bookmarked_at") or record.get("timestamp")) or now
            except (TypeError, ValueError, OSError):
                pass
            snapshots.append(
                Snapshot(
                    url=url,
                    timestamp=str((now + timedelta(microseconds=index)).timestamp()),
                    title=Snapshot._normalize_title_candidate(
                        str(record.get("title") or "").strip()[:512],
                        snapshot_url=url,
                    )
                    or None,
                    crawl=self,
                    parent_snapshot=parent_snapshot,
                    depth=depth,
                    status=Snapshot.StatusChoices.PAUSED if self.is_paused else Snapshot.StatusChoices.QUEUED,
                    retry_at=RETRY_AT_MAX if self.is_paused else (retry_at or now),
                    bookmarked_at=bookmarked_at,
                    created_at=now,
                ),
            )
        for snapshot in snapshots:
            snapshot.set_delete_at_from_config(self._config_value(config, "DELETE_AFTER", "0"))

        from archivebox.api.webhook_events import hook_subscriptions, snapshot_tag_rules
        from archivebox.api.webhook_membership import track_membership

        # Seeds and child URLs passed the same validation above. Batch both
        # so a large page doesn't hold up the worker with one DNS lookup and
        # transaction per link. Subscribers still need individual signals.
        created_snapshots = []
        if len(snapshots) > 1 and not hook_subscriptions(Snapshot).filter(signal__in=("CREATE", "M2M_ADD")).exists():
            from archivebox.core.models import Folder
            from archivebox.core.permissions import PERMISSIONS_PRIVATE
            from archivebox.misc.db import sqlite_immediate_transaction_mode
            from archivebox.misc.util import resolve_public_targets

            ids = [s.pk for s in snapshots]
            # Keep DNS out of the writer transaction. bulk_create still reads
            # current permissions and checks each URL at insertion time.
            targets = () if config.get("PERMISSIONS") == PERMISSIONS_PRIVATE else urls
            with resolve_public_targets(targets), sqlite_immediate_transaction_mode("default"), transaction.atomic(), track_membership(ids):
                folder_id = Folder.destination(type(self).objects.values_list("folder_id", flat=True).get(pk=self.pk))
                for snapshot in snapshots:
                    snapshot.folder_id = folder_id
                # The queryset inherits stored permissions and checks every
                # target. Read back only our inserts, in submission order.
                Snapshot.objects.bulk_create(snapshots, ignore_conflicts=True)
                inserted = Snapshot.objects.in_bulk(ids)
                created_snapshots = [inserted[pk] for pk in ids if pk in inserted]
                # Like Snapshot.save(), serialize default edits with the
                # insert so a later edit cannot resurrect a removed tag.
                tag_ids = {Tag.get_or_create_by_name(name)[0].pk for name in self.current_tag_names(for_update=True)}
                if tag_ids and snapshot_tag_rules("TAGGED", tag_ids).exists():
                    for snapshot in created_snapshots:
                        snapshot.add_tag_ids(tag_ids)
                elif tag_ids:
                    SnapshotTag.objects.bulk_create([SnapshotTag(snapshot=s, tag_id=t) for s in created_snapshots for t in tag_ids])
        else:
            for snapshot in snapshots:
                try:
                    snapshot.save()
                except IntegrityError:
                    continue
                except ValidationError as err:
                    print(f"[yellow][!] Skipping blocked discovered snapshot URL: {snapshot.url} ({err})[/yellow]")
                    continue
                created_snapshots.append(snapshot)
        if not created_snapshots:
            return []

        tag_names_by_url: dict[str, set[str]] = {}
        for snapshot in created_snapshots:
            tag_names = {
                *self.parse_tag_names(
                    deduped_records[snapshot.url].get("tags") or [],
                    pattern=self._config_value(config, "TAG_SEPARATOR_PATTERN", r"[,]"),
                ),
            }
            if tag_names:
                tag_names_by_url[snapshot.url] = tag_names

        tag_names = {tag for tags in tag_names_by_url.values() for tag in tags}
        if tag_names:
            tags_by_name = {tag.name: tag for tag in Tag.objects.filter(name__in=tag_names)}
            for name in sorted(tag_names - tags_by_name.keys()):
                # parse_tag_names() already decoded these names. Escape them so the
                # lookup does not strip literal text such as "a <b>" as markup.
                tags_by_name[name] = Tag.get_or_create_by_name(htmlencode(name))[0]
            with track_membership([snapshot.pk for snapshot in created_snapshots if snapshot.url in tag_names_by_url]):
                if snapshot_tag_rules("TAGGED", [tag.pk for tag in tags_by_name.values()]).exists():
                    for snapshot in created_snapshots:
                        snapshot.add_tag_ids(
                            [tags_by_name[name].pk for name in tag_names_by_url.get(snapshot.url, ()) if name in tags_by_name],
                            emit_relationship=False,
                        )
                else:
                    SnapshotTag.objects.bulk_create(
                        [
                            SnapshotTag(snapshot=snapshot, tag=tags_by_name[tag_name])
                            for snapshot in created_snapshots
                            for tag_name in tag_names_by_url.get(snapshot.url, ())
                            if tag_name in tags_by_name
                        ],
                        ignore_conflicts=True,
                    )

        return created_snapshots

    def is_finished(self) -> bool:
        """Check if crawl is finished (all snapshots sealed or no snapshots exist)."""
        from archivebox.core.models import Snapshot

        return not self.snapshot_set.filter(status__in=Snapshot.OPEN_STATES).exists()

    def can_start(self) -> bool:
        return bool(self.urls and self.get_urls_list())

    def has_finished_snapshots(self) -> bool:
        from archivebox.core.models import Snapshot

        snapshots = self.snapshot_set.all()
        return snapshots.exists() and not snapshots.exclude(status=Snapshot.StatusChoices.SEALED).exists()

    def mark_started(self) -> bool:
        now = timezone.now()
        updated = self.safe_update(
            {
                "status": self.StatusChoices.STARTED,
                "retry_at": now + timedelta(seconds=2),
            },
            extra_filter={"status": self.StatusChoices.QUEUED},
        )
        return updated

    def seal(self) -> bool:
        """Finalize a runner-owned Crawl without dispatching hooks directly."""
        from archivebox.core.models import Snapshot

        now = timezone.now()
        updated = self.safe_update(
            {
                "status": self.StatusChoices.SEALED,
                "retry_at": None,
                "modified_at": now,
            },
            refresh=False,
            extra_filter={"status__in": (*self.RUNNABLE_STATES, self.StatusChoices.SEALED)},
        )
        if not updated:
            self.refresh_from_db()
            return False
        self.status = self.StatusChoices.SEALED
        self.retry_at = None
        self.modified_at = now
        Snapshot.objects.filter(crawl_id=self.pk).schedule_for_sealing(when=timezone.now())
        self.cleanup_runtime()
        return True

    def advance_lifecycle(self) -> bool:
        """Advance one explicit lifecycle step after the runner claims this row."""
        if self.status == self.StatusChoices.PAUSED:
            return False
        if self.status == self.StatusChoices.QUEUED:
            if self.has_finished_snapshots():
                return self.seal()
            if not self.can_start():
                return False
            return self.mark_started()
        if self.status == self.StatusChoices.STARTED and self.is_finished():
            return self.seal()
        return False

    def cleanup_runtime(self) -> None:
        """Remove runner-owned runtime artifacts after abx-dl cleanup hooks finish."""
        if self.output_dir.exists():
            for pid_file in self.output_dir.glob("**/*.pid"):
                pid_file.unlink(missing_ok=True)

        persona = self.resolve_persona()
        if persona:
            persona.cleanup_runtime_for_crawl(self)
