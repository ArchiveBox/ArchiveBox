"""Base models using UUIDv7 for all id fields."""

__package__ = "archivebox.base_models"

import json
import os
import shutil
import stat
from typing import TYPE_CHECKING, Any

from archivebox.uuid_compat import CompactUUIDField, uuid7
from pathlib import Path

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import F
from django.db import transaction
from django.db.models.signals import pre_delete
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.urls import reverse_lazy
from django.conf import settings

if TYPE_CHECKING:
    from django_stubs_ext.db.models import TypedModelMeta
else:
    # django-stubs uses object at runtime too. Importing its package eagerly
    # loads Django's test framework and generic patches in every worker.
    TypedModelMeta = object

from archivebox.config import CONSTANTS


class PagedQuerySet(models.QuerySet):
    def paged_iterator(self, chunk_size: int = 500):
        """
        Iterate rows using bounded keyset pages instead of one streaming cursor.

        Django's iterator(chunk_size=...) still keeps a single SQLite SELECT
        cursor open until the full queryset is exhausted. That is fine for
        read-only exports, but update/migration code does filesystem work and
        writes while iterating; a long-lived read cursor there can stretch lock
        waits across thousands of rows. This respects the queryset's existing
        filters, order_by(), select_related(), and prefetch_related() state; if
        no ordering is defined, it falls back to primary-key order.
        """
        pk_field = self.model._meta.pk.name
        raw_ordering = tuple(self.query.order_by or self.model._meta.ordering or (pk_field,))

        if any(not isinstance(term, str) or term == "?" for term in raw_ordering):
            offset = 0
            while True:
                batch = list(self[offset : offset + chunk_size])
                if not batch:
                    break
                yield from batch
                offset += chunk_size
            return

        ordering = []
        for term in raw_ordering:
            assert isinstance(term, str)
            descending = term.startswith("-")
            field_name = term[1:] if descending else term
            if field_name == "pk":
                field_name = pk_field
            ordering.append(f"-{field_name}" if descending else field_name)

        ordered_field_names = [term.removeprefix("-") for term in ordering]
        try:
            if any(self.model._meta.get_field(field_name).null for field_name in ordered_field_names):
                offset = 0
                while True:
                    batch = list(self[offset : offset + chunk_size])
                    if not batch:
                        break
                    yield from batch
                    offset += chunk_size
                return
        except (AttributeError, FieldDoesNotExist):
            offset = 0
            while True:
                batch = list(self[offset : offset + chunk_size])
                if not batch:
                    break
                yield from batch
                offset += chunk_size
            return

        unique_field_names = {pk_field, *(field.name for field in self.model._meta.fields if field.unique)}
        if not any(field_name in unique_field_names for field_name in ordered_field_names):
            offset = 0
            while True:
                batch = list(self[offset : offset + chunk_size])
                if not batch:
                    break
                yield from batch
                offset += chunk_size
            return

        last_values = None
        value_field_names = tuple(dict.fromkeys([*ordered_field_names, pk_field]))
        while True:
            batch_qs = self.order_by(*ordering)
            if last_values is not None:
                page_filter = models.Q()
                for idx, term in enumerate(ordering):
                    descending = term.startswith("-")
                    field_name = term[1:] if descending else term
                    prefix = {ordered_field_names[i]: last_values[i] for i in range(idx)}
                    comparison = "lt" if descending else "gt"
                    page_filter |= models.Q(**prefix, **{f"{field_name}__{comparison}": last_values[idx]})
                # Anchor the OR tie-breaks with an explicit leading range so
                # SQLite/PG can seek the existing order index instead of
                # rescanning its prefix for every keyset page.
                first_comparison = "lte" if ordering[0].startswith("-") else "gte"
                batch_qs = batch_qs.filter(
                    page_filter,
                    **{f"{ordered_field_names[0]}__{first_comparison}": last_values[0]},
                )

            batch_rows = list(batch_qs.values_list(*value_field_names)[:chunk_size])
            if not batch_rows:
                break

            pk_idx = value_field_names.index(pk_field)
            row_ids = [row[pk_idx] for row in batch_rows]
            rows_by_id = {obj.pk: obj for obj in self.filter(pk__in=row_ids).order_by()}

            for row in batch_rows:
                row_id = row[pk_idx]
                obj = rows_by_id.get(row_id)
                if obj is not None:
                    yield obj

            last_values = batch_rows[-1][: len(ordered_field_names)]


def normalize_config_json_values(config: Any) -> Any:
    if not isinstance(config, dict):
        return config

    normalized = dict(config)
    for key, value in list(normalized.items()):
        if not isinstance(value, str) or len(value) < 2:
            continue
        if value[:1] != '"' or value[-1:] != '"':
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            continue
        if isinstance(decoded, str):
            normalized[key] = decoded
    return normalized


def get_or_create_system_user_pk(username="system"):
    User = get_user_model()
    # If there's exactly one superuser, use that for all system operations
    if User.objects.filter(is_superuser=True).count() == 1:
        return User.objects.filter(is_superuser=True).values_list("pk", flat=True)[0]
    # Otherwise get or create the system user
    user, _ = User.objects.get_or_create(
        username=username,
        defaults={"is_staff": True, "is_superuser": True, "email": "", "password": "!"},
    )
    return user.pk


class AutoDateTimeField(models.DateTimeField):
    """DateTimeField that automatically updates on save (legacy compatibility)."""

    def pre_save(self, model_instance, add):
        if add or self.attname not in model_instance.__dict__ or not model_instance.__dict__[self.attname]:
            value = timezone.now()
            setattr(model_instance, self.attname, value)
            return value
        return super().pre_save(model_instance, add)


class ModelWithURLs(models.Model):
    # Tags share these routes but keep their original integer primary keys.
    class Meta(TypedModelMeta):
        abstract = True

    @property
    def admin_change_url(self) -> str:
        return f"/admin/{self._meta.app_label}/{self._meta.model_name}/{self.pk}/change/"

    @property
    def api_url(self) -> str:
        return str(reverse_lazy("api-1:get_any", args=[self.pk]))

    @property
    def api_docs_url(self) -> str:
        return f"/api/v1/docs#/{self._meta.app_label.title()}%20Models/api_v1_{self._meta.app_label}_get_{self._meta.db_table}"


class ModelWithUUID(ModelWithURLs):
    created_by_id: int
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        default=get_or_create_system_user_pk,
        null=False,
        db_index=True,
    )

    class Meta(ModelWithURLs.Meta):
        abstract = True

    def __str__(self) -> str:
        return f"[{self.id}] {self.__class__.__name__}"


class ModelWithNotes(models.Model):
    """Mixin for models with a notes field."""

    notes = models.TextField(blank=True, null=False, default="")

    class Meta(TypedModelMeta):
        abstract = True


class ModelWithHealthStats(models.Model):
    """Mixin for models with health tracking fields."""

    num_uses_failed = models.PositiveIntegerField(default=0)
    num_uses_succeeded = models.PositiveIntegerField(default=0)

    class Meta(TypedModelMeta):
        abstract = True

    @property
    def admin_change_url(self) -> str:
        return f"/admin/{self._meta.app_label}/{self._meta.model_name}/{self.pk}/change/"

    @property
    def health(self) -> int:
        total = max(self.num_uses_failed + self.num_uses_succeeded, 1)
        return round((self.num_uses_succeeded / total) * 100)

    def increment_health_stats(self, success: bool):
        """Atomically increment success or failure counter using F() expression."""
        field = "num_uses_succeeded" if success else "num_uses_failed"
        type(self).objects.filter(pk=self.pk).update(
            **{
                field: F(field) + 1,
                "modified_at": timezone.now(),
            },
        )


class ModelWithConfig(models.Model):
    """Mixin for models with a JSON config field."""

    config = models.JSONField(default=dict, null=True, blank=True, editable=True)

    class Meta(TypedModelMeta):
        abstract = True

    def save(self, *args, **kwargs):
        normalized_config = normalize_config_json_values(self.config)
        if normalized_config != self.config:
            self.config = normalized_config
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = tuple(dict.fromkeys([*update_fields, "config"]))
        super().save(*args, **kwargs)


class ModelWithDeleteAfter(models.Model):
    delete_after_final_statuses: tuple[str, ...] = ()
    delete_at = models.DateTimeField(default=None, null=True, blank=True, db_index=True)

    class Meta(TypedModelMeta):
        abstract = True

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.delete_at is None:
            self.set_delete_at_from_config()
            if self.delete_at is not None and update_fields is not None:
                kwargs["update_fields"] = tuple(dict.fromkeys([*update_fields, "delete_at"]))
        super().save(*args, **kwargs)

    def get_delete_after_config_value(self):
        from archivebox.config.common import get_config

        return get_config(include_machine=False, resolve_plugins=False).DELETE_AFTER

    def set_delete_at_from_config(self, config_value=None) -> bool:
        if self.delete_at is not None:
            return False

        from archivebox.config.common import _environment_config, parse_delete_after

        # New rows and bulk inserts may receive a duration directly from saved
        # JSON. Respect the worker's DELETE_AFTER, including zero. A later
        # maintenance pass must not apply today's duration to historical rows.
        env = _environment_config()
        if "DELETE_AFTER" in env:
            if not self._state.adding and config_value is None:
                return False
            config_value = env["DELETE_AFTER"]
        duration = parse_delete_after(self.get_delete_after_config_value() if config_value is None else config_value)
        if duration is None:
            return False

        self.delete_at = (getattr(self, "created_at", None) or timezone.now()) + duration
        return True

    @classmethod
    def missing_delete_at_candidates(cls):
        return cls.objects.none()

    @classmethod
    def expired_candidates(cls):
        return cls.objects.filter(delete_at__isnull=False, delete_at__lte=timezone.now())

    @classmethod
    def delete_expired(cls, *, batch_size: int = 100, backfill_missing: bool = True, backfill_cursors: dict | None = None) -> int:
        if backfill_missing:
            # Bound the scanned rows BEFORE evaluating JSON policy/parent
            # joins. LIMIT on the policy query only bounded its output: finding
            # no matches could scan the entire history with a SQLite read lock.
            # The runner keeps a keyset cursor between idle passes, so disabled
            # policies cannot starve older rows. Restarting safely repeats work.
            page = cls.objects.order_by("-pk")
            before = backfill_cursors.get(cls) if backfill_cursors is not None else None
            if before is not None:
                page = page.filter(pk__lt=before)
            page_ids = list(page.values_list("pk", flat=True)[:batch_size])
            if backfill_cursors is not None:
                backfill_cursors[cls] = page_ids[-1] if len(page_ids) == batch_size else None
            missing_delete_at = list(cls.missing_delete_at_candidates().filter(pk__in=page_ids).order_by())
            for obj in missing_delete_at:
                if obj.set_delete_at_from_config():
                    cls.objects.filter(pk=obj.pk, delete_at__isnull=True).update(
                        delete_at=obj.delete_at,
                        modified_at=timezone.now(),
                    )

        # Keep the expiration sweep anchored on delete_at. Some large tables
        # have millions of final-status rows but almost no retained rows; adding
        # the status filter before SQLite has narrowed by delete_at can make the
        # runner scan the hot status index before it claims new work.
        due_pks = list(
            cls.expired_candidates().order_by("delete_at", "pk").values_list("pk", flat=True)[:batch_size],
        )
        if not due_pks:
            return 0

        queryset = cls.objects.filter(pk__in=due_pks)
        if cls.delete_after_final_statuses:
            queryset = queryset.filter(status__in=cls.delete_after_final_statuses)

        count = 0
        expired = list(queryset.order_by("delete_at", "pk"))
        for obj in expired:
            obj.delete()
            count += 1
        return count


class ModelWithOutputDir(ModelWithUUID):
    class Meta(ModelWithUUID.Meta):
        abstract = True

    if TYPE_CHECKING:
        has_retry_plugins: bool  # Annotated by settled().

    @classmethod
    def settled(cls, *, include_retries=False) -> models.QuerySet:
        # A sealed snapshot may have an explicit rerun pending. Only the
        # paged discovery queries may opt out to filter after LIMIT: filtering
        # JSON before LIMIT can force a full sort on PostgreSQL.
        rows = cls.objects.filter(status="sealed", retry_at__isnull=True).annotate(
            has_retry_plugins=models.Q(config__RETRY_PLUGINS__0__isnull=False),
        )
        return rows if include_retries else rows.filter(has_retry_plugins=False)

    def settled_capture(self):
        # A queued page can predate a transfer or a new capture with the
        # same UUID. Recheck the owner and the attempt before publishing.
        return type(self).settled().filter(pk=self.pk, created_by_id=self.created_by_id)

    _delete_signal_registered = False
    _prepared_delete_paths: tuple[Path, ...]

    # Saving metadata must not resolve or create output paths. The runner and
    # explicit artifact writers create their own directories when writing files;
    # on_commit would still make HTTP requests wait on remote archive storage.

    @property
    def output_dir_parent(self) -> str:
        return f"{self._meta.model_name}s"

    @property
    def output_dir_name(self) -> str:
        return str(self.id)

    @property
    def output_dir_str(self) -> str:
        return f"{self.output_dir_parent}/{self.output_dir_name}"

    @property
    def output_dir(self) -> Path:
        raise NotImplementedError(f"{self.__class__.__name__} must implement output_dir property")

    @property
    def output_dir_candidates(self) -> tuple[Path, ...]:
        return (Path(self.output_dir),)

    def output_paths_for_delete(self) -> tuple[Path, ...]:
        return self.output_dir_candidates

    @classmethod
    def validate_output_paths_for_delete(cls, paths) -> tuple[Path, ...]:
        from archivebox.misc.archive_ownership import archive_path_owner

        data_dir = CONSTANTS.DATA_DIR.resolve()
        safe_paths = []
        for raw_path in paths:
            path = Path(raw_path)
            # Resolve parents for containment, but never follow the final link:
            # deletion unlinks that entry, including dangling/cyclic symlinks.
            candidate = Path(os.path.abspath(path.parent.resolve() / path.name))
            if candidate == data_dir or not candidate.is_relative_to(data_dir):
                raise ValueError(f"Refusing to delete output path outside DATA_DIR: {path}")
            # Bulk account cleanup uses the normal snapshot queue. Check
            # the owner here while the parent is already resolved, so a
            # redirected subtree cannot delete another user's files.
            if archive_path_owner(CONSTANTS.USERS_DIR, path) != archive_path_owner(CONSTANTS.USERS_DIR, candidate):
                raise ValueError(f"Refusing to delete output belonging to another archive owner: {path}")
            safe_paths.append(path)
        return tuple(safe_paths)

    @classmethod
    def delete_output_paths(cls, paths) -> None:
        existing = []
        for path in dict.fromkeys(Path(raw_path) for raw_path in paths):
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            existing.append((path, mode))
        cls.validate_output_paths_for_delete(path for path, _mode in existing)
        for path, mode in existing:
            if stat.S_ISLNK(mode) or stat.S_ISREG(mode):
                path.unlink(missing_ok=True)
            elif stat.S_ISDIR(mode):
                try:
                    shutil.rmtree(path)
                except FileNotFoundError:
                    # A concurrent remover or remote filesystem can remove the
                    # root during rmtree. Still verify absence below; a missing
                    # descendant must not hide a root that remains or reappears.
                    pass
            # lstat also catches dangling symlinks and propagates mount and
            # permission errors rather than mistaking them for absence.
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise OSError(f"Output path still exists after deletion: {path}")

    def schedule_delete_cleanup(self, *, using: str | None = None) -> None:
        """Capture output paths before DB deletion and remove them after commit."""
        paths = getattr(self, "_prepared_delete_paths", None)
        if paths is None:
            # Cascades run pre_delete inside atomic(). Capture only the paths
            # derived from DB fields. delete_output_paths validates containment
            # after commit, before touching any of the selected files.
            paths = self.output_dir_candidates
        transaction.on_commit(lambda: self.delete_output_paths(paths), using=using)

    @classmethod
    def register_delete_signal(cls) -> None:
        if cls._delete_signal_registered:
            return

        def schedule_output_dir_cleanup(sender, instance, using, origin=None, **kwargs):
            if getattr(origin, "_output_files_deleted", False):
                return
            if not isinstance(instance, ModelWithOutputDir):
                return
            instance.schedule_delete_cleanup(using=using)

        pre_delete.connect(
            schedule_output_dir_cleanup,
            dispatch_uid="archivebox.output_dir_cleanup_on_delete",
            weak=False,
        )
        cls._delete_signal_registered = True
