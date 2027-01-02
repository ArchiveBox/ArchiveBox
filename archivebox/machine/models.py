from __future__ import annotations

__package__ = "archivebox.machine"

import platform
import signal
import sys
from pathlib import Path
from django_compact_uuid import CompactUUIDField, uuid7
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import connections, transaction
from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db.models import Q
from django.utils import timezone

from archivebox.config import CONSTANTS
from archivebox.config.common import _environment_config, is_sensitive_config_key, rprint
from archivebox.config.paths import get_native_machine_guid
from django_abx_search.pagination.models import PagedQuerySet
from archivebox.base_models.models import ModelWithDeleteAfter, normalize_config_json_values
from archivebox.workers.models import ModelWithQueue
from .detect import get_host_guid, get_vm_info, get_host_network, get_host_stats

from django_machine_process import models as machine_models

if TYPE_CHECKING:
    from archivebox.core.models import ArchiveResult

PROCESS_PID_NAMESPACE_KEY = "_ARCHIVEBOX_PID_NAMESPACE"
PROCESS_STDOUT_FILE_KEY = "_ARCHIVEBOX_STDOUT_FILE"
PROCESS_STDERR_FILE_KEY = "_ARCHIVEBOX_STDERR_FILE"
# Retention and runtime cleanup query these keys directly in SQL. Hook
# context and log paths also belong only to the individual invocation.
PROCESS_ENV_KEYS = frozenset(
    {
        PROCESS_PID_NAMESPACE_KEY,
        PROCESS_STDOUT_FILE_KEY,
        PROCESS_STDERR_FILE_KEY,
        "DELETE_AFTER",
        "ARCHIVEBOX_RULE_ID",
        "SNAP_DIR",
        "EXTRA_CONTEXT",
    },
)


def _get_process_binary_env_keys(plugin_name: str, hook_path: str, env: dict[str, Any] | None) -> list[str]:
    env = env or {}
    plugin_name = str(plugin_name or "").strip()
    hook_path = str(hook_path or "").strip()
    plugin_key = plugin_name.upper().replace("-", "_")
    keys: list[str] = []
    seen: set[str] = set()

    def add(key: str) -> None:
        if key and key not in seen and env.get(key):
            seen.add(key)
            keys.append(key)

    if plugin_key:
        add(f"{plugin_key}_BINARY")

    try:
        from archivebox.plugins.discovery import discover_plugin_configs

        plugin_schema = discover_plugin_configs().get(plugin_name, {})
        schema_keys = [key for key in (plugin_schema.get("properties") or {}) if key.endswith("_BINARY")]
    except Exception:
        schema_keys = []

    schema_keys.sort(
        key=lambda key: (
            key != f"{plugin_key}_BINARY",
            key,
        ),
    )
    for key in schema_keys:
        add(key)

    if plugin_name.startswith("search_backend_"):
        backend_name = plugin_name.removeprefix("search_backend_").upper().replace("-", "_")
        configured_engine = str(env.get("SEARCH_BACKEND_ENGINE") or "").strip().upper().replace("-", "_")
        if backend_name and backend_name == configured_engine:
            add(f"{backend_name}_BINARY")

    hook_suffix = Path(hook_path).suffix.lower()
    if hook_suffix == ".js":
        add("NODE_BINARY")

    return keys


class Machine(machine_models.Machine):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    # Keep ID before GUID in the narrow identity lookup after overriding the primary key.
    guid = models.CharField(max_length=64, default=None, null=False, unique=True, editable=False)
    get_host_guid = staticmethod(get_host_guid)
    get_vm_info = staticmethod(get_vm_info)
    get_host_stats = staticmethod(get_host_stats)

    @classmethod
    def identity_filter(cls, guid):
        identity = Q(guid=guid)
        if native_guid := get_native_machine_guid():
            # Reuse records created before the architecture became part of the GUID.
            identity |= Q(guid=native_guid, os_arch__iexact=platform.machine())

        return identity

    @staticmethod
    def initial_config():
        try:
            from archivebox.config.collection import _coerce_from_str_dict, _load_file_config_dict

            file_config, _file_mtime = _load_file_config_dict()
            config = _coerce_from_str_dict(file_config)
        except Exception:
            config = {}

        return config

    def needs_recheck(self):
        # A rolling upgrade must advertise the new build on first registration,
        # even when the weekly OS and hardware sample is still fresh.
        changed_version = (self.stats or {}).get("archivebox_version") != CONSTANTS.VERSION

        return changed_version or super().needs_recheck()

    def reconcile_config(self):
        # Reconcile before any save can mirror stale DB config over file edits.
        try:
            from archivebox.config.collection import collection_identity, sync_machine_and_file

            # First registration can happen from within the config mirror.
            # Its recursion guard must not skip collection initialization.
            if not settings.ARCHIVEBOX_COLLECTION_ID:
                settings.ARCHIVEBOX_COLLECTION_ID = collection_identity(self)
            sync_machine_and_file(self)
        except Exception as err:
            import logging

            logging.getLogger(__name__).warning("Unable to reconcile collection config; keeping file (%s)", type(err).__name__)

    def to_json(self) -> dict:
        """
        Convert Machine model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION
        from archivebox.config.common import redact_sensitive_config

        return {
            "type": "Machine",
            "schema_version": VERSION,
            "id": str(self.id),
            "guid": self.guid,
            "hostname": self.hostname,
            "hw_in_docker": self.hw_in_docker,
            "hw_in_vm": self.hw_in_vm,
            "hw_manufacturer": self.hw_manufacturer,
            "hw_product": self.hw_product,
            "hw_uuid": self.hw_uuid,
            "os_arch": self.os_arch,
            "os_family": self.os_family,
            "os_platform": self.os_platform,
            "os_kernel": self.os_kernel,
            "os_release": self.os_release,
            "stats": self.stats,
            "config": redact_sensitive_config(self.config),
        }

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None):
        """
        Update Machine config from JSON dict.

        Args:
            record: JSON dict with 'config': {key: value} patch
            overrides: Not used

        Returns:
            Machine instance or None
        """
        config_patch = machine_models.sanitize_machine_config(record.get("config"))
        if config_patch:
            machine = Machine.current()
            machine.config = {**machine_models.sanitize_machine_config(machine.config), **config_patch}
            machine.save(update_fields=["config"])
            return machine
        return None

    def save(self, *args, **kwargs):
        strict_config_mirror = kwargs.pop("strict_config_mirror", False)
        normalized_config = normalize_config_json_values(self.config)
        if normalized_config != self.config:
            self.config = normalized_config
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = tuple(dict.fromkeys([*update_fields, "config"]))

        # Apply explicit edits to the cached instance without making the next
        # read repeat host detection, sanitation, or config reconciliation.
        update_fields = kwargs.get("update_fields")
        if not self._state.adding and (update_fields is None or "config" in update_fields):
            from archivebox.config.collection import preserve_db_secret
            from archivebox.misc.db import sqlite_immediate_transaction_mode

            # Serialize the read/merge/write with the storage setup form. A
            # cached Machine object must never restore an old connection.
            using = kwargs.get("using") or self._state.db or "default"
            with sqlite_immediate_transaction_mode(using), transaction.atomic(using=using):
                preserve_db_secret(self, using)
                super().save(*args, **kwargs)
        else:
            super().save(*args, **kwargs)

        # Mirror Machine.config into ArchiveBox.conf so the two stores stay
        # 1:1. Skipped when ``update_fields`` is set and doesn't touch
        # ``config`` (binary autodetection + ``hostname``/``stats`` refreshes
        # save fields we don't need to disk-mirror, which keeps hot paths
        # zero-IO). Errors during mirroring are swallowed: the DB write
        # already succeeded and we don't want a config-file write hiccup to
        # turn a routine save into a 500. Settings editors opt into strict
        # reporting so they can accurately show a partial save.
        if update_fields is not None and "config" not in update_fields:
            return
        # A load-balanced admin request may edit a different Machine. That
        # node reconciles its own file at startup. Never replace this node's
        # paths and settings with the remote machine's configuration.
        if self.guid != get_host_guid():
            local = type(self)._current or type(self).current_readonly(fields=("id", "guid"))
            if local is None or local.pk != self.pk:
                return
        try:
            from archivebox.config.collection import mirror_machine_config_to_file

            mirror_machine_config_to_file(self.config, strict=strict_config_mirror)
        except Exception:
            if strict_config_mirror:
                raise


class NetworkInterface(machine_models.NetworkInterface):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    get_host_network = staticmethod(get_host_network)


class Binary(machine_models.Binary, ModelWithQueue):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)

    INITIAL_STATE = machine_models.Binary.StatusChoices.QUEUED
    ACTIVE_STATE = machine_models.Binary.StatusChoices.QUEUED
    FINAL_STATES = (machine_models.Binary.StatusChoices.INSTALLED,)
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, ACTIVE_STATE)
    active_state: str = machine_models.Binary.StatusChoices.QUEUED
    warn_on_save_outside_runner = False

    class Meta(machine_models.Binary.Meta, ModelWithQueue.Meta):
        app_label = "machine"

    @property
    def output_dir(self) -> Path:
        """
        Get output directory for this binary's hook logs.
        Path: data/machines/{machine_uuid}/binaries/{binary_name}/{binary_uuid}
        """
        return CONSTANTS.DATA_DIR / "machines" / str(self.machine_id) / "binaries" / self.name / str(self.id)

    def to_json(self) -> dict:
        """
        Convert Binary model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION

        return {
            "type": "Binary" if self.is_valid else "BinaryRequest",
            "schema_version": VERSION,
            "id": str(self.id),
            "machine_id": str(self.machine_id),
            "name": self.name,
            "binproviders": self.binproviders,
            "overrides": self.overrides,
            "binprovider": self.binprovider,
            "abspath": self.abspath,
            "version": self.version,
            "sha256": self.sha256,
            "status": self.status,
        }

    @classmethod
    def from_json(cls, record: dict[str, Any], overrides: dict[str, Any] | None = None):
        binary = super().from_json(record, overrides)
        if binary and binary.abspath:
            from archivebox.config.common import get_config

            binary.symlink_to_lib_bin_after_commit(get_config().ABXPKG_LIB_DIR / "bin")
        return binary

    def run(self):
        """
        Execute binary installation through the ArchiveBox binary runner.
        """
        from archivebox.services.binary_service import run_binary

        run_binary(str(self.id))

    def install(self) -> bool:
        """Run one synchronous installation attempt for a claimed Binary."""
        if self.status == self.StatusChoices.INSTALLED:
            return True
        if not self.can_install:
            return False

        rprint(f"[cyan]      🔄 installing {self.name}[/cyan]", file=sys.stderr)
        self.run()
        self.refresh_from_db()
        if self.status != self.StatusChoices.INSTALLED:
            self.update_and_requeue(
                retry_at=timezone.now() + timedelta(seconds=300),
                status=self.StatusChoices.QUEUED,
            )
            self.increment_health_stats(success=False)
            raise RuntimeError(f"Binary {self.name} installation failed")

        self.update_and_requeue(retry_at=None, status=self.StatusChoices.INSTALLED)
        self.increment_health_stats(success=True)
        return True

    def advance_lifecycle(self) -> bool:
        """Advance the explicit binary lifecycle after its queue row is claimed."""
        return self.install()

    def install_claimed(self, *, lock_seconds: int = 600) -> bool:
        if not self.claim_processing_lock(lock_seconds=lock_seconds):
            return False
        self.refresh_from_db()
        return self.advance_lifecycle()

    def cleanup(self):
        """
        Clean up background binary installation hooks.

        Called after an installation attempt if needed (not typically used for binaries
        since installations are foreground, but included for consistency).
        """

        # Clean up .pid files from output directory
        output_dir = self.output_dir
        if output_dir.exists():
            for pid_file in output_dir.glob("**/*.pid"):
                pid_file.unlink(missing_ok=True)


class ProcessQuerySet(machine_models.ProcessQuerySet):
    def filesystem_background_jobs(self, kinds, *, statuses=(), claimed_at=None, include_shared=False, all_machines=False):
        """Return only this machine's registered work unless inspecting peers."""
        from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs
        from archivebox.storage.cleanup import destination

        jobs = filesystem_background_jobs()
        kinds = tuple(kinds)
        if not kinds or not all(kind in jobs for kind in kinds):
            return self.none()
        accepted = Q(process_type=Process.TypeChoices.WORKER)
        leased = [kind for kind in kinds if jobs[kind].get("leased")]
        if not all_machines:
            # A web-only server may submit a transfer to any worker using
            # the same storage, and display its upload counts. A peer's
            # local index, filesystem and checkpoints still belong to it.
            parent = Process.current_readonly()
            machine = parent.machine_id if parent else Machine.current_readonly(fields=["pk"])
            owned = Q(machine_id=machine)
            if include_shared:
                shared = [kind for kind in kinds if jobs[kind].get("shared")]
                owned |= Q(worker_type__in=shared + leased)
                # Signed requests validate their destination when opened.
                commands = [kind for kind in shared if jobs[kind].get("command")]
                if commands:
                    accepted &= ~Q(worker_type__in=commands) | Q(env___ARCHIVE_STORAGE_WORKER=destination())
            accepted &= owned
        if leased:
            accepted &= ~Q(worker_type__in=leased) | Q(cmd__0=destination())
        types = Q(worker_type__in=kinds)
        if claimed_at is not None:
            # The storage worker renews retry_at while doing I/O. Ordinary
            # commands run as subprocesses and have no such lease.
            types = Q(worker_type__in=[kind for kind in kinds if kind not in leased]) | Q(worker_type__in=leased, retry_at__gt=claimed_at)
        states = Q(status__in=statuses) if statuses else Q()
        # SQLite must seek by status or it walks years of exited batches.
        # PostgreSQL retains old "running" entries for every capture hook
        # until vacuum. Polling that index rechecked 1.9M rows for four
        # jobs. Let it seek by worker_type and retry_at instead. CASE keeps
        # the other predicate out of the index choice on both engines.
        by_type = "running" in statuses and connections[self.db].vendor == "postgresql"
        seek, check = (types, states) if by_type else (states, types)
        return self.filter(seek, models.Case(models.When(accepted & check, then=True), default=False)).order_by()

    def uploads(self, key, *, all_machines=False):
        rows = self.filter(status=Process.StatusChoices.RUNNING, env__STORAGE_UPLOAD=key)
        if all_machines:
            return rows
        machine = Machine.current_readonly(fields=["pk"])
        return rows.filter(machine=machine) if machine else rows.none()

    def update(self, *, hook_subscribed=None, **kwargs):
        from archivebox.api.webhook_events import track_lifecycle_update

        # A hook exit checks subscriptions alongside this attempt's ID.
        # All other updates still check for lifecycle rules as usual.
        if hook_subscribed is False:
            return super().update(**kwargs)
        with track_lifecycle_update(self, kwargs):
            return super().update(**kwargs)


class ProcessManager(machine_models.ProcessManager.from_queryset(ProcessQuerySet)):
    """Manager for Process model."""

    if TYPE_CHECKING:
        # Django forwards these methods from ProcessQuerySet.
        def filesystem_background_jobs(
            self,
            kinds,
            *,
            statuses=(),
            claimed_at=None,
            include_shared=False,
            all_machines=False,
        ) -> ProcessQuerySet: ...
        def uploads(self, key, *, all_machines=False) -> ProcessQuerySet: ...

    def create_for_archiveresult(self, archiveresult, **kwargs):
        """
        Create a Process record for an ArchiveResult.

        Called during migration and when creating new ArchiveResults.
        """
        iface = kwargs.get("iface") or NetworkInterface.current()

        # Defaults from ArchiveResult if not provided
        defaults = {
            "machine": iface.machine,
            "pwd": kwargs.get("pwd") or str(archiveresult.snapshot.output_dir / archiveresult.plugin),
            "cmd": kwargs.get("cmd") or [],
            "status": "queued",
            "timeout": kwargs.get("timeout", 120),
            "env": kwargs.get("env", {}),
            "iface": iface,
        }
        defaults.update(kwargs)

        process = self.create(**defaults)
        return process


class Process(machine_models.Process, ModelWithDeleteAfter):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    pid_namespace_key = PROCESS_PID_NAMESPACE_KEY
    stdout_file_key = PROCESS_STDOUT_FILE_KEY
    stderr_file_key = PROCESS_STDERR_FILE_KEY
    process_env_keys = PROCESS_ENV_KEYS
    successful_exit_codes = (0, 10)

    class TypeChoices(models.TextChoices):
        SUPERVISORD = "supervisord", "Supervisord"
        ORCHESTRATOR = "orchestrator", "Orchestrator"
        SERVER = "server", "Server"
        UPDATE = "update", "Update"
        ADD = "add", "Add"
        SEARCH = "search", "Search"
        WORKER = "worker", "Worker"
        CLI = "cli", "CLI"
        HOOK = "hook", "Hook"
        BINARY = "binary", "Binary"

    # Process type (cli, worker, orchestrator, binary, supervisord)
    process_type = models.CharField(
        max_length=16,
        choices=TypeChoices.choices,
        default=TypeChoices.CLI,
        db_index=True,
        help_text="Type of process (cli, worker, orchestrator, binary, supervisord)",
    )

    unmanaged_types = (TypeChoices.SERVER, TypeChoices.ADD, TypeChoices.UPDATE)
    timeout_types = (TypeChoices.HOOK, TypeChoices.BINARY)
    archiveresult: ArchiveResult
    export_report: dict

    delete_after_final_statuses = (machine_models.Process.StatusChoices.EXITED,)

    objects = ProcessManager()  # pyright: ignore[reportIncompatibleVariableOverride]

    class Meta(machine_models.Process.Meta, ModelWithDeleteAfter.Meta):
        app_label = "machine"
        verbose_name = "Process"
        verbose_name_plural = "Processes"
        indexes = [
            models.Index(fields=["machine", "status", "retry_at"]),
            models.Index(fields=["binary", "exit_code"]),
            models.Index(fields=["pid", "started_at"]),
            models.Index(fields=["process_type", "worker_type", "pwd", "started_at"]),
            models.Index(fields=["machine", "process_type", "-modified_at"], name="mach_proc_recent_idx"),
            models.Index(fields=["machine", "status", "process_type"], name="mach_proc_running_idx"),
            # Deleting a ConfigSet checks every possible consumer, even if
            # ArchiveBox already removed its hooks. NULL cannot reference it.
            models.Index(fields=["config_set"], condition=Q(config_set__isnull=False), name="mach_proc_config_set_idx"),
        ]
        constraints = [
            # Scope takeover to one machine and data directory so other nodes
            # can run different crawls in the same collection. Process claims
            # in crawls/locks.py keep each crawl and its snapshots together.
            models.UniqueConstraint(
                fields=["machine", "pwd"],
                condition=Q(status="running", process_type="orchestrator", worker_type="worker_runner"),
                name="single_active_runner_per_data_dir",
            ),
        ]

    def unowned_exit_code(self) -> int:
        # A hook without a recorded exit code must not count as a successful result.
        return 128 + signal.SIGTERM if self.process_type == self.TypeChoices.HOOK else 0

    def save(self, *args, hook_subscribed=None, **kwargs):
        fields = kwargs.get("update_fields")
        from archivebox.api.webhook_events import check_hook_subscriptions

        with check_hook_subscriptions(self, fields, kwargs.get("using") or self._state.db, subscribed=hook_subscribed):
            super().save(*args, **kwargs)

    @classmethod
    def expired_candidates(cls):
        # Exclude protected creators before LIMIT so a full batch of them cannot
        # permanently starve later expired processes.
        return super().expired_candidates().exclude(config_sets__isnull=False)

    def get_delete_after_config_value(self):
        value = self.get_process_env_value("DELETE_AFTER")
        if value not in (None, ""):
            return value
        value = (self.machine.config or {}).get("DELETE_AFTER")
        if value not in (None, ""):
            return value
        return "0"

    @classmethod
    def missing_delete_at_candidates(cls):
        return (
            cls.objects.filter(delete_at__isnull=True)
            .filter(Q(env__has_key="DELETE_AFTER") | Q(machine__config__has_key="DELETE_AFTER"))
            .select_related("machine")
            .only("id", "created_at", "delete_at", "env", "machine__config")
        )

    @property
    def plugin(self) -> str:
        """Get plugin name from associated ArchiveResult (if any)."""
        try:
            return self.archiveresult.plugin
        except ObjectDoesNotExist:
            return ""

    @property
    def hook_name(self) -> str:
        """Get hook name from associated ArchiveResult (if any)."""
        try:
            return self.archiveresult.hook_name
        except ObjectDoesNotExist:
            return ""

    def to_json(self) -> dict:
        """
        Convert Process model instance to a JSON-serializable dict.
        """
        from archivebox.config import VERSION

        record = {
            "type": "Process",
            "schema_version": VERSION,
            "id": str(self.id),
            "machine_id": str(self.machine_id),
            "parent_id": str(self.parent_id) if self.parent_id else None,
            "process_type": self.process_type,
            "worker_type": self.worker_type,
            "cmd": self.cmd,
            "pwd": self.pwd,
            "status": self.status,
            "exit_code": self.exit_code,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
        }
        # Include optional fields if set
        if self.binary_id:
            record["binary_id"] = str(self.binary_id)
        if self.pid:
            record["pid"] = self.pid
        if self.timeout:
            record["timeout"] = self.timeout
        return record

    def prepare_hook_start(self, *, plugin_name: str, hook_path: str):
        """Resolve binary, duplicate start and webhook subscriptions in one read."""
        from archivebox.api.webhook_events import hook_subscriptions

        references: list[str] = []
        for key in _get_process_binary_env_keys(plugin_name, hook_path, self.env):
            value = str(self.env.get(key) or "").strip()
            if value and value not in references:
                references.append(value)

        if self.cmd:
            cmd_0 = str(self.cmd[0]).strip()
            if cmd_0 and cmd_0 not in references:
                references.append(cmd_0)

        # Configured binaries precede launchers. Prefer an exact path over
        # either spelling of the name before trying the next reference.
        priority = []
        for ref in references:
            for condition in (Q(abspath=ref), Q(name=Path(ref).name), Q(name=ref)):
                priority.append(models.When(condition, then=models.Value(len(priority))))
        names = {name for ref in references for name in (Path(ref).name, ref)}
        candidates = Binary.objects.filter(Q(abspath__in=references) | Q(name__in=names), machine_id=self.machine_id)
        candidates = candidates.order_by(models.Case(*priority, output_field=models.IntegerField()), "-modified_at")
        previous = Process.objects.filter(machine_id=self.machine_id, started_at=self.started_at)
        if self.pid:
            previous = previous.filter(pid=self.pid)
        else:
            previous = previous.filter(process_type=self.process_type, worker_type=self.worker_type, pwd=self.pwd)

        # The machine always exists, even on the first run of an unknown
        # hook. Independent scalar subqueries avoid three network round trips
        # without caching a subscription or installed binary across events.
        self.binary_id, prior_id, subscribed = (
            Machine.objects.filter(pk=self.machine_id)
            .values_list(
                models.Subquery(candidates.values("pk")[:1]),
                models.Subquery(previous.order_by("-modified_at").values("pk")[:1]),
                models.Exists(hook_subscriptions(Process)),
            )
            .get()
        )
        return prior_id, subscribed

    @classmethod
    def parse_records_from_text(cls, text: str) -> list[dict]:
        """Parse JSONL records from raw text using the shared JSONL parser."""
        from archivebox.misc.jsonl import parse_line

        records: list[dict] = []
        if not text:
            return records
        for line in text.splitlines():
            record = parse_line(line)
            if record and record.get("type"):
                records.append(record)
        return records

    def get_records(self) -> list[dict]:
        """Parse JSONL records from this process's stdout."""
        stdout = self.stdout
        if not stdout and self.stdout_file and self.stdout_file.exists():
            stdout = self.stdout_file.read_text(errors="replace")
        return self.parse_records_from_text(stdout or "")

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None):
        """
        Create/update Process from JSON dict.

        Args:
            record: JSON dict with 'id' or process details
            overrides: Optional dict of field overrides

        Returns:
            Process instance or None
        """
        process_id = record.get("id")
        if process_id:
            try:
                return Process.objects.get(id=process_id)
            except Process.DoesNotExist:
                pass
        return None

    @classmethod
    def filesystem_background_job(cls, worker_type, items, *, machine_id=None, parent_id=None):
        """Construct the same request for a single enqueue or a bulk insert."""
        from django.core.exceptions import ValidationError
        from django.db.models.functions import Now
        from archivebox.storage.cleanup import destination
        from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs, rescan_command

        job = filesystem_background_jobs()[worker_type]
        if not items:
            raise ValueError("A filesystem background job needs at least one item")
        if job.get("signed"):
            # A delete signal may target an offline peer while the current
            # machine is inside the collector transaction. Its signed payload
            # binds both the original scope and the requested operation.
            if machine_id is None or len(items) != 1:
                raise ValueError("Invalid storage cleanup request")
            command = ()
        else:
            parent = cls.current_readonly()
            if parent is None or machine_id is not None or parent_id is not None:
                raise ValidationError("The current ArchiveBox process is not registered.")
            machine_id, parent_id = parent.machine_id, parent.pk
            command = [destination()] if job.get("leased") else rescan_command() if job.get("scan") else job["command"]
        # SQLite's millisecond clock can put a Python timestamp just in
        # the future. The on-commit worker must see the new job immediately.
        return cls(
            machine_id=machine_id,
            parent_id=parent_id,
            process_type=cls.TypeChoices.WORKER,
            worker_type=worker_type,
            cmd=[*command, *items],
            env={"_ARCHIVE_STORAGE_WORKER": destination()} if job.get("shared") and not job.get("signed") else {},
            retry_at=Now(),
        )

    @classmethod
    def current_env(cls):
        env = super().current_env()
        # Record this process's override once. Later cleanup can run under a
        # different environment, and an empty duration disables retention.
        if (delete_after := _environment_config().get("DELETE_AFTER")) is not None:
            env["DELETE_AFTER"] = delete_after.strip() or "0"

        return env

    @classmethod
    def _detect_process_type(cls) -> str:
        """
        Detect the type of the current process from sys.argv.

        ``archivebox add --bg`` is a fire-and-forget queue write — it does not
        run the runner or own the runtime stack — so it's classified as CLI
        instead of ADD. The ADD process_type is reserved for the foreground
        ``archivebox add`` flow that actually takes over the runtime stack via
        ``current_command(TypeChoices.ADD, ...)``. Misclassifying ``--bg`` as
        ADD makes ``runtime_stack_owner`` treat it as a newer stack owner for
        the few seconds it's alive, knocks the running ``archivebox server``
        out of leadership, and triggers a supervisord tear-down + respawn
        cycle (~5s of dead time per add). Detecting bg here at insert time
        avoids any race window where the row briefly exists as ADD before a
        higher-level demotion.
        """
        argv = [str(arg) for arg in sys.argv]
        argv_str = " ".join(argv).lower()
        executable = Path(argv[0]).name.lower() if argv else ""

        if executable == "supervisord" or any(arg.startswith("--configuration=") for arg in argv[1:]):
            return cls.TypeChoices.SUPERVISORD
        elif "runner_watch" in argv_str:
            return cls.TypeChoices.WORKER
        elif "archivebox server" in argv_str:
            return cls.TypeChoices.SERVER
        elif "archivebox update" in argv_str:
            # Never publish a foreground claim, even briefly, for an online migration.
            return cls.TypeChoices.CLI
        elif "archivebox add" in argv_str:
            if "--bg" in sys.argv:
                return cls.TypeChoices.CLI
            return cls.TypeChoices.ADD
        elif "archivebox search" in argv_str or "archivebox list" in argv_str:
            return cls.TypeChoices.SEARCH
        elif "archivebox run" in argv_str:
            # The runner gate can see this row before mark_running() sets worker_type.
            # A maintenance daemon must never compete with the runner for ownership.
            if "--maintenance-only" in argv and ("--daemon" in argv or "-d" in argv):
                return cls.TypeChoices.WORKER
            return cls.TypeChoices.ORCHESTRATOR
        elif "archivebox" in argv_str:
            return cls.TypeChoices.CLI
        else:
            return cls.TypeChoices.BINARY

    @property
    def hook_script_name(self) -> str | None:
        """Best-effort hook filename extracted from the process command."""
        if self.process_type != self.TypeChoices.HOOK or not self.cmd:
            return None

        for arg in self.cmd:
            arg = str(arg)
            if arg.startswith("-"):
                continue
            candidate = Path(arg).name
            if candidate.startswith("on_") and Path(candidate).suffix in {".py", ".js", ".sh"}:
                return candidate

        return None

    @property
    def runtime_dir(self) -> Path | None:
        """Directory where this process stores runtime stdout/stderr logs."""
        if not self.pwd:
            return None

        base_dir = Path(self.pwd)
        hook_name = self.hook_script_name
        if hook_name:
            return base_dir / ".hooks" / hook_name
        return base_dir

    @property
    def rule_worker(self):
        if self.worker_type == "rules":
            return self
        if self.worker_type == "rule" and self.parent and self.parent.worker_type == "rules":
            return self.parent
        return None

    def poll(self) -> int | None:
        # Native actions run inside the worker. Scripts have independent PIDs.
        if self.process_type != self.TypeChoices.WORKER or self.status != self.StatusChoices.RUNNING or not (worker := self.rule_worker):
            return super().poll()
        if worker.is_running:
            return None

        # The rule worker commits its checkpoint in stdout and publishes
        # its own exit. Generic polling would replace that checkpoint with
        # the log file and assume success if the worker died mid-batch.
        self.refresh_from_db()
        if self.status == self.StatusChoices.RUNNING:
            self.mark_exited(exit_code=1)
        return self.exit_code

    def read_logs(self):
        # The complete logs remain on disk. Site exports can append one
        # progress line per snapshot, so polling their state must not load
        # or persist the entire log on an interactive request.
        if self.worker_type == "site-export":
            from archivebox.misc.logging_util import read_process_log_tail

            if self.stdout_file:
                self.stdout = read_process_log_tail(self.stdout_file).decode("utf-8", errors="replace")
            if self.stderr_file:
                self.stderr = read_process_log_tail(self.stderr_file).decode("utf-8", errors="replace")
        else:
            super().read_logs()

    def wait(self, timeout: int | None = None) -> int:
        from archivebox.config.constants import CONSTANTS

        timeout = timeout or self.timeout
        if self.process_type == self.TypeChoices.HOOK:
            timeout = min(int(timeout), int(CONSTANTS.MAX_HOOK_RUNTIME_SECONDS))

        return super().wait(timeout)

    @classmethod
    def cleanup_orphaned_workers(cls) -> int:
        """
        Mark orphaned worker/hook processes as EXITED in the DB.

        Orphaned if:
        - Root (orchestrator/cli) is not running, or
        - No orchestrator/cli ancestor exists.

        Standalone worker runs (archivebox run --snapshot-id) are allowed.
        """
        cleaned = 0

        from archivebox.workers.filesystem_background_jobs import filesystem_background_jobs

        # Select active IDs through the existing status index first. Combining
        # type/status directly let SQLite prefer the historical type index and
        # scan 350k processes to return zero workers (blocking writes for 12s).
        active_ids = cls.objects.filter(status=cls.StatusChoices.RUNNING).order_by().values("pk")
        running_children = cls.objects.filter(
            pk__in=active_ids,
            machine=Machine.current(),
            process_type__in=[cls.TypeChoices.WORKER, cls.TypeChoices.HOOK],
        )

        # Close each bounded read before inspecting processes or writing their state.
        for proc in cast(PagedQuerySet, running_children.order_by("pk")).paged_iterator(chunk_size=100):
            # A rule can outlive the command that started it. Only the
            # worker's own PID tells us whether it still owns the checkpoint.
            if proc.process_type == cls.TypeChoices.WORKER and proc.rule_worker:
                cleaned += int(proc.poll() is not None)
                continue

            if not proc.is_running:
                proc.mark_exited(
                    exit_code=proc.exit_code if proc.exit_code is not None else proc.unowned_exit_code(),
                )
                cleaned += 1
                continue

            # A live script still belongs to its worker after a server restart.
            if proc.process_type == cls.TypeChoices.HOOK and (worker := proc.rule_worker) and worker.is_running:
                continue

            # Transfers and account deletions own their exit status. Marking a
            # live job as orphaned can admit a second writer to the same files
            # while the first is still moving or removing them.
            if proc.process_type == cls.TypeChoices.WORKER and proc.worker_type in filesystem_background_jobs():
                continue

            # A supervised server can outlive a killed runner. Its surviving
            # hooks still own output files, so the live server root alone must
            # not preserve them or let a replacement capture write concurrently.
            if any(ancestor.process_type == cls.TypeChoices.ORCHESTRATOR and not ancestor.is_running for ancestor in proc.ancestors):
                proc.kill_tree()
                cleaned += 1
                continue

            root = proc.root
            # Standalone worker/hook process (run directly)
            if root.id == proc.id and root.process_type in (cls.TypeChoices.WORKER, cls.TypeChoices.HOOK):
                continue

            # If root is an active ArchiveBox command/orchestrator, keep it.
            if (
                root.process_type
                in (
                    cls.TypeChoices.ORCHESTRATOR,
                    cls.TypeChoices.SERVER,
                    cls.TypeChoices.UPDATE,
                    cls.TypeChoices.ADD,
                    cls.TypeChoices.SEARCH,
                    cls.TypeChoices.CLI,
                )
                and root.is_running
            ):
                continue

            proc.mark_exited(
                exit_code=proc.exit_code if proc.exit_code is not None else proc.unowned_exit_code(),
            )
            cleaned += 1

        if cleaned:
            rprint(f"[yellow]🧹 Cleaned up {cleaned} orphaned worker/hook process record(s)[/yellow]")
        return cleaned


class ConfigSet(machine_models.ConfigSet):
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False)
    is_sensitive_config_key = staticmethod(is_sensitive_config_key)
    source_models = (
        settings.AUTH_USER_MODEL,
        "machine.Machine",
        "machine.Process",
        "personas.Persona",
        "crawls.CrawlSchedule",
        "crawls.Crawl",
        "core.Snapshot",
    )

    @staticmethod
    def collect_result_processes(instance, origin, **kwargs):
        # Django sends all pre_delete signals before deleting a model's rows.
        # Collect once per cascade, not one reverse ConfigSet scan per plugin.
        if instance.process_id:
            vars(origin).setdefault("_result_processes", set()).add(instance.process_id)

    @classmethod
    def delete_result_processes(cls, origin, using, **kwargs):
        ids = vars(origin).pop("_result_processes", None)
        if ids:
            cls.delete_capture_history(using, ids, set())

    @classmethod
    def delete_capture_history(cls, using, process_ids, config_ids):
        from itertools import batched

        processes = Process.objects.using(using)
        configs = cls.objects.using(using)
        for batch in batched(process_ids, 500):
            # A transferred snapshot can still use its original crawl's
            # environment. ConfigSet.process is the writer (often the runner),
            # not the hook that consumed it. Never cascade back to that writer.
            rows = processes.filter(pk__in=batch, archiveresult__isnull=True, config_sets__isnull=True)
            config_ids.update(rows.exclude(config_set=None).values_list("config_set_id", flat=True))
            rows.only("pk").delete()
        # Configuration is shared by concurrent hooks. Remove unused leaves
        # first, revisiting their parents only when the last child disappears.
        while config_ids:
            parents = set()
            for batch in batched(config_ids, 500):
                used = processes.filter(config_set_id__in=batch).values("config_set_id")
                leaves = configs.filter(pk__in=batch, children__isnull=True).exclude(pk__in=used)
                candidates = dict(leaves.values_list("pk", "parent_id"))
                if candidates:
                    # Normal edits and standalone deletes remain forbidden.
                    models.QuerySet.delete(configs.filter(pk__in=candidates))
                    parents.update(parent for parent in candidates.values() if parent)
            config_ids = parents

    @classmethod
    def clear_created_from(cls, sender, instance, using, **kwargs):
        source_type = ContentType.objects.db_manager(using).get_for_model(sender)
        matches = cls.objects.using(using).filter(created_from_type=source_type, created_from_id=str(instance.pk))
        if sender._meta.label in ("crawls.Crawl", "core.Snapshot"):
            ids = set(matches.values_list("pk", flat=True))
            if sender._meta.label == "crawls.Crawl":
                # QuerySet.delete() bypasses Crawl.delete(). The setup hooks
                # and binary processes have no ArchiveResult of their own.
                executions = instance.capture_processes().using(using)
            else:
                # Earlier attempts and hooks without a result still have
                # their exact snapshot directory in pwd on each machine.
                executions = Process.objects.using(using).filter(
                    Q(config_set_id__in=ids) | Q(pwd__endswith=f"/{instance.pk}") | Q(pwd__contains=f"/{instance.pk}/"),
                    process_type__in=("hook", "binary"),
                    created_at__gte=instance.created_at,
                )
            cls.delete_capture_history(using, set(executions.values_list("pk", flat=True)), ids)
        # A surviving consumer still needs the exact inherited configuration.
        # GenericForeignKey has no SET_NULL, so clear only the source link.
        models.QuerySet.update(matches, created_from_type=None, created_from_id=None)
