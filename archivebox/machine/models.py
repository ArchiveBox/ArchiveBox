from __future__ import annotations

__package__ = "archivebox.machine"

import json
import os
import platform
import signal
import sys
import time
import uuid
import socket
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from django_compact_uuid import CompactUUIDField, uuid7
from datetime import timedelta, datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connections, transaction
from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db.models import Q, QuerySet
from django.db.models.lookups import IContains
from django.db.models.query_utils import DeferredAttribute
from django.utils import timezone
from django.utils.functional import cached_property

from archivebox.config import CONSTANTS
from archivebox.config.common import _environment_config, is_sensitive_config_key, rprint
from archivebox.config.paths import get_native_machine_guid
from django_queryset_pagination.models import PagedQuerySet
from archivebox.base_models.models import ModelWithDeleteAfter, ModelWithHealthStats, normalize_config_json_values
from archivebox.workers.models import ModelWithQueue
from .detect import get_host_guid, get_os_info, get_vm_info, get_host_network, get_host_stats

_psutil: Any | None = None
try:
    import psutil as _psutil_import

    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
else:
    _psutil = _psutil_import

if TYPE_CHECKING:
    import psutil
    from archivebox.core.models import ArchiveResult
else:
    psutil = cast(Any, _psutil)

_CURRENT_MACHINE: Machine | None = None
_CURRENT_INTERFACE: NetworkInterface | None = None
_CURRENT_PROCESS: Process | None = None

MACHINE_RECHECK_INTERVAL = 7 * 24 * 60 * 60
NETWORK_INTERFACE_RECHECK_INTERVAL = 1 * 60 * 60
PID_REUSE_WINDOW = timedelta(hours=24)  # Max age for considering a PID match valid
PROCESS_TIMEOUT_GRACE = timedelta(seconds=30)  # Extra margin before force-cleaning timed-out RUNNING rows
START_TIME_TOLERANCE = 5.0  # Seconds tolerance for start time matching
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
        "CACHE_CANDIDATES",
    },
)


def get_current_pid_namespace() -> str:
    """Return the OS PID namespace that makes numeric PIDs meaningful."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return f"host:{socket.gethostname()}"


def _default_exit_code_for_unowned_process(process_type: str) -> int:
    # Hooks are externally visible work items. If their owning runner disappeared
    # before recording the real exit code, retrying is safer than converting an
    # unknown interrupted extraction into a durable success/no-result row.
    return 128 + signal.SIGTERM if process_type == Process.TypeChoices.HOOK else 0


def _canonical_binary_name(name: Any) -> str:
    name = str(name or "").strip()
    if "/" in name or "\\" in name or name.startswith("~"):
        return Path(name).expanduser().name
    return name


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


def _sanitize_machine_config(config: dict[str, Any] | None, *, lib_dir: str | Path | None = None) -> dict[str, Any]:
    """Validate ``Machine.config`` in place.

    Drops stale ``*_BINARY`` overrides whose path no longer exists (including
    broken managed symlinks after uninstall or a lib_dir move). Existing
    external paths are valid user overrides, regardless of ``lib_dir``.
    This is stale-path cleanup, not executable/provider validation. Non-``_BINARY`` keys
    (``BASE_URL``, ``SERVER_SECURITY_MODE``, plugin tunables, etc.) are
    pass-through — they're arbitrary config overrides and not ours to filter.
    """
    if not isinstance(config, dict):
        return {}

    sanitized = dict(config)
    for key, value in list(sanitized.items()):
        if not str(key).endswith("_BINARY"):
            continue
        if not isinstance(value, str):
            continue
        value = value.strip()
        if not value:
            sanitized.pop(key, None)
            continue
        if "/" in value or value.startswith("~"):
            try:
                path = Path(value).expanduser()
                if not path.exists():
                    sanitized.pop(key, None)
                    continue
            except OSError:
                sanitized.pop(key, None)
    return sanitized


class MachineManager(models.Manager):
    def current(self) -> Machine:
        return Machine.current()


class Machine(ModelWithHealthStats):
    emoji: str = "🖥️"

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    guid = models.CharField(max_length=64, default=None, null=False, unique=True, editable=False)
    hostname = models.CharField(max_length=63, default=None, null=False)
    hw_in_docker = models.BooleanField(default=False, null=False)
    hw_in_vm = models.BooleanField(default=False, null=False)
    hw_manufacturer = models.CharField(max_length=63, default=None, null=False)
    hw_product = models.CharField(max_length=63, default=None, null=False)
    hw_uuid = models.CharField(max_length=255, default=None, null=False)
    os_arch = models.CharField(max_length=15, default=None, null=False)
    os_family = models.CharField(max_length=15, default=None, null=False)
    os_platform = models.CharField(max_length=63, default=None, null=False)
    os_release = models.CharField(max_length=63, default=None, null=False)
    os_kernel = models.CharField(max_length=255, default=None, null=False)
    stats = models.JSONField(default=dict, null=True, blank=True)
    config = models.JSONField(
        default=dict,
        null=True,
        blank=True,
        help_text="Machine-specific config overrides.",
    )
    num_uses_failed = models.PositiveIntegerField(default=0)
    num_uses_succeeded = models.PositiveIntegerField(default=0)

    objects = MachineManager()  # pyright: ignore[reportIncompatibleVariableOverride]
    networkinterface_set: models.Manager[NetworkInterface]

    class Meta(ModelWithHealthStats.Meta):
        app_label = "machine"

    @classmethod
    def current_readonly(cls, *, fields: Iterable[str] | None = None) -> Machine | None:
        """Read the current machine without registration, refresh, or config writes.

        Web requests must see committed DB edits even if mirroring them to
        ArchiveBox.conf fails. Use the indexed lookup rather than another global
        cache whose freshness depends on a different store's modification time.
        """
        guid = get_host_guid()
        identity = Q(guid=guid)
        if native_guid := get_native_machine_guid():
            # Reuse records created before the architecture became part of the GUID.
            identity |= Q(guid=native_guid, os_arch__iexact=platform.machine())
        machines = cls.objects.filter(identity)
        if fields is not None:
            # Frequent liveness checks need identity only, not config/stats JSON
            # and hardware details. Keep GUID loaded for the existing preference
            # when both legacy and architecture-specific records match.
            machines = machines.only(*fields, "guid")

        def is_legacy(machine: Machine) -> bool:
            return machine.guid != guid

        return min(machines, key=is_legacy, default=None)

    @classmethod
    def current(cls) -> Machine:
        global _CURRENT_MACHINE
        if _CURRENT_MACHINE is not None:
            return _CURRENT_MACHINE

        # Host detection, sanitation, and config reconciliation run only on
        # initial registration, never on cached reads.
        machine = cls.current_readonly()
        if machine is None:
            config = {}
            try:
                from archivebox.config.collection import _coerce_from_str_dict, _load_file_config_dict

                file_config, _file_mtime = _load_file_config_dict()
                config = _coerce_from_str_dict(file_config)
            except Exception:
                config = {}
            machine, _ = cls.objects.get_or_create(
                guid=get_host_guid(),
                defaults=dict(
                    hostname=socket.gethostname(),
                    config=config,
                    **get_os_info(),
                    **get_vm_info(),
                    stats=get_host_stats(),
                ),
            )
        # A rolling upgrade must advertise the new build on first registration,
        # even when the weekly OS and hardware sample is still fresh.
        changed_version = (machine.stats or {}).get("archivebox_version") != CONSTANTS.VERSION
        needs_recheck = changed_version or timezone.now() >= machine.modified_at + timedelta(seconds=MACHINE_RECHECK_INTERVAL)
        # Reconcile before any save can mirror stale DB config over file edits.
        try:
            from archivebox.config.collection import collection_identity, sync_machine_and_file

            # First registration can happen from within the config mirror.
            # Its recursion guard must not skip collection initialization.
            if not settings.ARCHIVEBOX_COLLECTION_ID:
                settings.ARCHIVEBOX_COLLECTION_ID = collection_identity(machine)
            sync_machine_and_file(machine)
        except Exception as err:
            import logging

            logging.getLogger(__name__).warning("Unable to reconcile collection config; keeping file (%s)", type(err).__name__)
        if needs_recheck:
            for key, value in {
                "hostname": socket.gethostname(),
                **get_os_info(),
                **get_vm_info(),
                "stats": get_host_stats(),
            }.items():
                setattr(machine, key, value)
            machine.save(
                update_fields=[
                    "hostname",
                    "hw_in_docker",
                    "hw_in_vm",
                    "hw_manufacturer",
                    "hw_product",
                    "hw_uuid",
                    "os_arch",
                    "os_family",
                    "os_platform",
                    "os_release",
                    "os_kernel",
                    "stats",
                    "modified_at",
                ],
            )
        machine = cls._sanitize_config(machine)
        # Publish only after initialization is complete.
        _CURRENT_MACHINE = machine
        return machine

    @classmethod
    def _sanitize_config(cls, machine: Machine) -> Machine:
        # Stale-path cleanup accepts existing paths in any directory. Resolving
        # the full plugin configuration just to pass an unused lib_dir repeated
        # startup work without changing which overrides survive.
        sanitized = _sanitize_machine_config(machine.config)
        current = machine.config or {}
        if sanitized != current:
            machine.config = sanitized
            machine.save(update_fields=["config", "modified_at"])
        return machine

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
        config_patch = _sanitize_machine_config(record.get("config"))
        if config_patch:
            machine = Machine.current()
            machine.config = {**_sanitize_machine_config(machine.config), **config_patch}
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
        global _CURRENT_MACHINE
        if _CURRENT_MACHINE is not None and _CURRENT_MACHINE.pk == self.pk:
            for field in self._meta.concrete_fields:
                if field.attname in self.__dict__ and (update_fields is None or field.name in update_fields):
                    setattr(_CURRENT_MACHINE, field.attname, self.__dict__[field.attname])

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
            local = _CURRENT_MACHINE or type(self).current_readonly(fields=("id", "guid"))
            if local is None or local.pk != self.pk:
                return
        try:
            from archivebox.config.collection import mirror_machine_config_to_file

            mirror_machine_config_to_file(self.config, strict=strict_config_mirror)
        except Exception:
            if strict_config_mirror:
                raise


class NetworkInterfaceManager(models.Manager):
    def current(self) -> NetworkInterface:
        return NetworkInterface.current()


class NetworkInterface(ModelWithHealthStats):
    emoji: str = "🌐"

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    machine = models.ForeignKey(Machine, on_delete=models.CASCADE, default=None, null=False)
    mac_address = models.CharField(max_length=17, default=None, null=False, editable=False)
    ip_public = models.GenericIPAddressField(default=None, null=False, editable=False)
    ip_local = models.GenericIPAddressField(default=None, null=False, editable=False)
    dns_server = models.GenericIPAddressField(default=None, null=False, editable=False)
    hostname = models.CharField(max_length=63, default="", null=False)
    iface = models.CharField(max_length=15, default="", null=False)
    # Keep historical values in existing collections after removing geolocation.
    isp = models.CharField(max_length=63, default="", null=False)
    city = models.CharField(max_length=63, default="", null=False)
    region = models.CharField(max_length=63, default="", null=False)
    country = models.CharField(max_length=63, default="", null=False)
    objects = NetworkInterfaceManager()  # pyright: ignore[reportIncompatibleVariableOverride]
    machine_id: uuid.UUID

    class Meta(ModelWithHealthStats.Meta):
        app_label = "machine"
        unique_together = (("machine", "ip_public", "ip_local", "dns_server"),)
        constraints = [
            models.UniqueConstraint(
                fields=["machine", "ip_public", "ip_local", "dns_server"],
                name="unique_network_interface_identity",
            ),
        ]

    @classmethod
    def current(cls, refresh: bool = False) -> NetworkInterface:
        global _CURRENT_INTERFACE
        machine = Machine.current()
        if _CURRENT_INTERFACE and _CURRENT_INTERFACE.machine_id == machine.id:
            if not refresh:
                # Callers that pass refresh=False are asking for attribution to
                # the currently known interface, not for public-IP probing.
                # Maintenance paths create many short-lived services per run;
                # expiring this in-memory object by age forced every crawl to
                # hit external network APIs even though Process rows only need
                # a stable existing FK. Active downloading paths opt into live
                # detection with refresh=True.
                return _CURRENT_INTERFACE
            if timezone.now() < _CURRENT_INTERFACE.modified_at + timedelta(seconds=NETWORK_INTERFACE_RECHECK_INTERVAL):
                return _CURRENT_INTERFACE
        _CURRENT_INTERFACE = None

        if not refresh:
            _CURRENT_INTERFACE = cls.objects.filter(machine=machine).order_by("-modified_at", "-created_at").first()
            if _CURRENT_INTERFACE is not None:
                return _CURRENT_INTERFACE

        net_info = get_host_network()
        lookup = dict(
            machine=machine,
            ip_public=net_info.pop("ip_public"),
            ip_local=net_info.pop("ip_local"),
            dns_server=net_info.pop("dns_server"),
        )
        _CURRENT_INTERFACE = cls.objects.filter(**lookup).order_by("-modified_at", "-created_at").first()
        if _CURRENT_INTERFACE is None:
            try:
                _CURRENT_INTERFACE = cls.objects.create(**lookup, **net_info)
            except IntegrityError:
                _CURRENT_INTERFACE = cls.objects.filter(**lookup).order_by("-modified_at", "-created_at").first()
                if _CURRENT_INTERFACE is None:
                    raise
        else:
            # Avoid update_or_create() here: command startup calls this before
            # leadership handoff, and SQLite should not take a write lock unless
            # the cached interface metadata is actually stale.
            stale = timezone.now() >= _CURRENT_INTERFACE.modified_at + timedelta(seconds=NETWORK_INTERFACE_RECHECK_INTERVAL)
            if refresh or stale:
                updates = ["modified_at"]
                for key, value in net_info.items():
                    if _CURRENT_INTERFACE.__dict__.get(key) != value:
                        setattr(_CURRENT_INTERFACE, key, value)
                        updates.append(key)
                # Renew an expired check even on a stable network. Otherwise
                # every later crawl blocks on public IP detection again.
                if stale or len(updates) > 1:
                    _CURRENT_INTERFACE.save(update_fields=updates)
        assert _CURRENT_INTERFACE is not None
        return _CURRENT_INTERFACE


class BinaryManager(models.Manager.from_queryset(PagedQuerySet)):  # ty: ignore[unsupported-base]
    def get_valid_binary(self, name: str, machine: Machine | None = None) -> Binary | None:
        """Get a valid Binary for the given name on the current machine, or None if not found."""
        machine = machine or Machine.current()
        return (
            self.filter(
                machine=machine,
                name__iexact=name,
            )
            .exclude(abspath="")
            .exclude(abspath__isnull=True)
            .order_by("-modified_at")
            .first()
        )


class Binary(ModelWithHealthStats, ModelWithQueue):
    """
    Tracks a binary on a specific machine.

    Simple queue lifecycle with 2 states:
    - queued: Binary needs to be installed
    - installed: Binary installed successfully (abspath, version, sha256 populated)

    Installation is synchronous during queued→installed transition.
    If installation fails, Binary stays in queued with retry_at set for later retry.

    BinaryService claims queued rows with a conditional update, then run()
    emits an abxpkg BinaryRequestEvent and persists the resolved installation.
    The database row is the only lifecycle state; there is intentionally no
    second in-memory state machine to reconcile after a worker interruption.
    """

    emoji: str = "🔧"

    if TYPE_CHECKING:
        process_set: models.Manager[Process]

    class StatusChoices(models.TextChoices):
        QUEUED = "queued", "Queued"
        INSTALLED = "installed", "Installed"

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)
    machine = models.ForeignKey(Machine, on_delete=models.CASCADE, null=False)

    # Binary metadata
    name = models.CharField(max_length=63, default="", null=False, blank=True, db_index=True)
    binproviders = models.CharField(
        max_length=127,
        default="env",
        null=False,
        blank=True,
        help_text="Comma-separated list of allowed providers: apt,brew,pip,npm,env",
    )
    overrides = models.JSONField(
        default=dict,
        blank=True,
        help_text="Provider-specific overrides: {'apt': {'install_args': ['pkg']}, ...}",
    )

    # Installation results (populated after installation)
    binprovider = models.CharField(
        max_length=31,
        default="",
        null=False,
        blank=True,
        help_text="Provider that successfully installed this binary",
    )
    abspath = models.CharField(max_length=255, default="", null=False, blank=True)
    version = models.CharField(max_length=32, default="", null=False, blank=True)
    sha256 = models.CharField(max_length=64, default="", null=False, blank=True)

    # Durable queue lifecycle fields
    status = ModelWithQueue.StatusField(choices=StatusChoices.choices, default=StatusChoices.QUEUED, max_length=16)
    retry_at = ModelWithQueue.RetryAtField(
        default=timezone.now,
        help_text="When to retry this binary installation",
    )

    # Health stats
    num_uses_failed = models.PositiveIntegerField(default=0)
    num_uses_succeeded = models.PositiveIntegerField(default=0)

    machine_id: uuid.UUID

    INITIAL_STATE = StatusChoices.QUEUED
    ACTIVE_STATE = StatusChoices.QUEUED
    FINAL_STATES = (StatusChoices.INSTALLED,)
    FINAL_OR_ACTIVE_STATES = (*FINAL_STATES, ACTIVE_STATE)
    active_state: str = StatusChoices.QUEUED
    warn_on_save_outside_runner = False

    objects: ClassVar[BinaryManager] = BinaryManager()  # pyright: ignore[reportIncompatibleVariableOverride]

    class Meta(ModelWithHealthStats.Meta, ModelWithQueue.Meta):
        app_label = "machine"
        verbose_name = "Binary"
        verbose_name_plural = "Binaries"
        unique_together = (("machine", "name", "abspath", "version", "sha256"),)

    def __str__(self) -> str:
        return f"{self.name}@{self.binprovider}+{self.abspath}@{self.version}"

    @property
    def is_valid(self) -> bool:
        """A binary is valid if it has a resolved path and is marked installed."""
        return bool(self.abspath) and self.status == self.StatusChoices.INSTALLED

    @property
    def can_install(self) -> bool:
        return bool(self.name and self.binproviders)

    @cached_property
    def binary_info(self) -> dict:
        """Return info about the binary."""
        return {
            "name": self.name,
            "abspath": self.abspath,
            "version": self.version,
            "binprovider": self.binprovider,
            "is_valid": self.is_valid,
        }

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

    @staticmethod
    def from_json(record: dict[str, Any], overrides: dict[str, Any] | None = None):
        """
        Create/update Binary from JSON dict.

        Handles two cases:
        1. From binaries.json: creates queued binary with name, binproviders, overrides
        2. From hook output: updates binary with abspath, version, sha256, binprovider

        Args:
            record: JSON dict with 'name' and either:
                    - 'binproviders', 'overrides' (from binaries.json)
                    - 'abspath', 'version', 'sha256', 'binprovider' (from hook output)
            overrides: Not used

        Returns:
            Binary instance or None
        """
        name = _canonical_binary_name(record.get("name"))
        if not name:
            return None

        from abxpkg.config import resolve_env_projection

        abspath = record.get("abspath") or ""
        if abspath:
            # Registration must use the same installation path as bus events
            # and hook cache projection, while preserving virtualenv launchers.
            abspath = resolve_env_projection(abspath)
        if not abspath and "binproviders" not in record and "overrides" not in record:
            return None

        defaults = {
            "binprovider": record.get("binprovider", "env"),
            "status": Binary.StatusChoices.INSTALLED if abspath else Binary.StatusChoices.QUEUED,
            "retry_at": None if abspath else timezone.now(),
        }
        if "binproviders" in record:
            defaults["binproviders"] = record["binproviders"]
        if "overrides" in record:
            defaults["overrides"] = record["overrides"] if isinstance(record["overrides"], dict) else {}

        # A name is not an installation identity: migrations and multiple
        # providers legitimately keep several paths/versions of the same tool.
        # Match the model's unique key so registration cannot overwrite binary
        # metadata referenced by historical Processes or raise MultipleObjectsReturned.
        # A resolved path is sufficient; the CLI deliberately permits no version.
        binary, _ = Binary.objects.update_or_create(
            machine=Machine.current(),
            name=name,
            abspath=abspath,
            version=record.get("version") or "",
            sha256=record.get("sha256") or "",
            defaults=defaults,
        )
        if abspath:
            from archivebox.config.common import get_config

            binary.symlink_to_lib_bin_after_commit(get_config().ABXPKG_LIB_DIR / "bin")
        return binary

    def _allowed_binproviders(self) -> set[str] | None:
        """Return the allowed binproviders for this binary, or None for wildcard."""
        providers = str(self.binproviders or "").strip()
        if not providers or providers == "*":
            return None
        return {provider.strip() for provider in providers.split(",") if provider.strip()}

    def run(self):
        """
        Execute binary installation through the ArchiveBox binary runner.
        """
        from archivebox.workers.runner import run_binary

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

    def symlink_to_lib_bin(self, lib_bin_dir: str | Path) -> Path | None:
        """
        Symlink this binary into a derived lib/bin directory for human-facing convenience.

        After a binary is installed by any binprovider (pip, npm, brew, apt, etc),
        we can optionally expose a flat convenience directory for shell users.
        ArchiveBox/abx-dl runtime lookup must use the provider-specific ABXPKG_LIB_DIR
        paths, not this indirection.

        Args:
            lib_bin_dir: Path to the derived convenience bin dir (e.g., /data/lib/bin)

        Returns:
            Path to the created symlink, or None if symlinking failed

        Example:
            >>> binary = Binary.objects.get(name='yt-dlp')
            >>> binary.symlink_to_lib_bin('/data/lib/arm64-darwin/bin')
            Path('/data/lib/arm64-darwin/bin/yt-dlp')
        """
        import sys
        from pathlib import Path

        if not self.abspath:
            return None

        binary_abspath = Path(self.abspath).resolve()
        lib_bin_dir = Path(lib_bin_dir).resolve()
        binary_parts = binary_abspath.parts
        try:
            app_index = next(index for index, part in enumerate(binary_parts) if part.endswith(".app"))
        except StopIteration:
            app_index = -1

        # Create the derived convenience bin dir if it doesn't exist.
        try:
            lib_bin_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, PermissionError) as e:
            print(f"Failed to create lib/bin convenience dir {lib_bin_dir}: {e}", file=sys.stderr)
            return None

        # Expose the canonical Binary.name in the convenience bin dir. Some providers point
        # abspath at implementation files like cli.js or manifest.json; those
        # are valid targets, but they are not user-facing binary names.
        binary_name = _canonical_binary_name(self.name) or binary_abspath.name
        symlink_path = lib_bin_dir / binary_name

        if app_index != -1 and len(binary_parts) > app_index + 2 and binary_parts[app_index + 1 : app_index + 3] == ("Contents", "MacOS"):
            if symlink_path.exists() or symlink_path.is_symlink():
                try:
                    symlink_path.unlink()
                except (OSError, PermissionError) as e:
                    print(f"Failed to remove existing file at {symlink_path}: {e}", file=sys.stderr)
                    return None
            return binary_abspath

        # Remove existing symlink/file if it exists
        if symlink_path.exists() or symlink_path.is_symlink():
            try:
                # Check if it's already pointing to the right place
                if symlink_path.is_symlink() and symlink_path.resolve() == binary_abspath:
                    # Already correctly symlinked, nothing to do
                    return symlink_path

                # Remove old symlink/file
                symlink_path.unlink()
            except (OSError, PermissionError) as e:
                print(f"Failed to remove existing file at {symlink_path}: {e}", file=sys.stderr)
                return None

        # Create new symlink
        try:
            symlink_path.symlink_to(binary_abspath)
            return symlink_path
        except (OSError, PermissionError) as e:
            print(f"Failed to create symlink {symlink_path} -> {binary_abspath}: {e}", file=sys.stderr)
            return None

    def symlink_to_lib_bin_after_commit(self, lib_bin_dir: str | Path) -> None:
        """
        Symlink after the current DB transaction commits.

        Binary rows are projections of provider/hook state and are allowed to be
        updated directly, but filesystem writes must not run while an outer
        transaction is still open. Refetch after commit so the symlink points at
        the committed row, not a possibly-rolled-back in-memory value.
        """
        binary_id = self.id
        lib_bin_path = Path(lib_bin_dir)

        def create_symlink() -> None:
            binary = type(self).objects.filter(id=binary_id).first()
            if binary is not None:
                binary.symlink_to_lib_bin(lib_bin_path)

        transaction.on_commit(create_symlink)


# =============================================================================
# Process Model
# =============================================================================


class ProcessEnv(DeferredAttribute):
    """Keep Process.env lazy, including on a Process loaded by select_related()."""

    def __set__(self, instance, values):
        # A data descriptor also runs for non-deferred fields in __dict__.
        vars(instance)["env"] = values
        # Assignment replaces the entire environment. Preserve the inherited
        # keys so save() can detach when the replacement omits one of them.
        if not instance._state.adding:
            vars(instance)["_env_replaced"] = True

    def __get__(self, instance, cls=None):
        values = super().__get__(instance, cls)
        if instance is None:
            return values
        process = cast("Process", instance)
        if not process.config_set_id:
            return values
        # Cache the actual dict so callers can still use process.env.update().
        # A field assignment or refresh_from_db replaces the dict.
        fields = vars(process)
        if fields.get("_env_config_id") != process.config_set_id:
            fields["_env_config"] = cast("ConfigSet", process.config_set).get_config()
            fields["_env_config_id"] = process.config_set_id
            if not fields.get("_env_replaced"):
                # Nested edits must not change the comparison used by pre_save.
                values = fields["env"] = deepcopy(fields["_env_config"]) | values
        return values


class ProcessEnvField(models.JSONField):
    descriptor_class = ProcessEnv

    def deconstruct(self):
        # The existing JSON column only needs a different Python accessor.
        name, _, args, kwargs = super().deconstruct()
        return name, "django.db.models.JSONField", args, kwargs

    def pre_save(self, model_instance, add):
        env = super().pre_save(model_instance, add)
        # Saving a Process after reading env must not copy shared keys back.
        if cast("Process", model_instance).config_set_id:
            return ConfigSet.overrides(env, vars(model_instance)["_env_config"])
        return env


@ProcessEnvField.register_lookup
class ProcessEnvContains(IContains):
    def as_sql(self, compiler, connection):
        inline, params = super().as_sql(compiler, connection)
        if not self.rhs_is_direct_value() or not isinstance(self.lhs, models.expressions.Col):
            return inline, params
        # Find matching keys once, then pass them only to children that
        # still inherit them. A raw search of all parents would resurrect
        # removed settings. Keep this subquery independent of Process rows.
        alias = compiler.quote_name(self.lhs.alias)
        if connection.vendor == "postgresql":
            entries = "jsonb_each_text(c.config)"
            inherited = "NOT (c.config ? m.key OR c.removed_keys ? m.key)"
            # Keep the recursive CTE out of a correlated PostgreSQL subplan.
            predicate = f"{alias}.id IN"
            visible = """
                SELECT p.id FROM machine_process p JOIN matches m ON p.config_set_id = m.id
                WHERE NOT (p.env ? m.key)
            """
        else:
            entries = "json_each(c.config)"
            inherited = """
                NOT EXISTS (SELECT 1 FROM json_each(c.config) WHERE key = m.key)
                AND NOT EXISTS (SELECT 1 FROM json_each(c.removed_keys) WHERE value = m.key)
            """
            # SQLite indexes the materialized matches by id. Check inline
            # overrides only for matching keys, without another Process scan.
            predicate = "EXISTS"
            visible = f"""
                SELECT 1 FROM matches m WHERE m.id = {alias}.config_set_id
                AND NOT EXISTS (SELECT 1 FROM json_each({alias}.env) WHERE key = m.key)
            """
        sql = rf"""
            ({inline} OR {predicate} (
                WITH RECURSIVE matches(id, key) AS MATERIALIZED (
                    SELECT c.id, entry.key FROM machine_configset c, {entries} entry
                    WHERE UPPER(entry.key) LIKE UPPER(%s) ESCAPE '\'
                        OR UPPER(CAST(entry.value AS text)) LIKE UPPER(%s) ESCAPE '\'
                    UNION ALL
                    SELECT c.id, m.key FROM machine_configset c
                    JOIN matches m ON c.parent_id = m.id WHERE {inherited}
                )
                {visible}
            ))
        """
        term = "%" + connection.ops.prep_for_like_query(str(self.rhs)) + "%"
        return sql, (*params, term, term)


class ProcessQuerySet(PagedQuerySet):
    def archive_jobs(self, kinds, *, statuses=(), claimed_at=None, include_shared=False, all_machines=False):
        """Return only this machine's registered work unless inspecting peers."""
        from archivebox.workers.archive_jobs import archive_jobs
        from archivebox.storage.cleanup import destination

        jobs = archive_jobs()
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

        if "env" in kwargs and "config_set" not in kwargs and "config_set_id" not in kwargs:
            kwargs["config_set_id"] = None
        # A hook exit checks subscriptions alongside this attempt's ID.
        # All other updates still check for lifecycle rules as usual.
        if hook_subscribed is False:
            return super().update(**kwargs)
        with track_lifecycle_update(self, kwargs):
            return super().update(**kwargs)


class ProcessManager(models.Manager.from_queryset(ProcessQuerySet)):  # ty: ignore[unsupported-base]
    """Manager for Process model."""

    if TYPE_CHECKING:
        # Django forwards these methods from ProcessQuerySet.
        def archive_jobs(self, kinds, *, statuses=(), claimed_at=None, include_shared=False, all_machines=False) -> ProcessQuerySet: ...
        def uploads(self, key, *, all_machines=False) -> ProcessQuerySet: ...

    def current(self) -> Process:
        """Get the Process record for the current OS process."""
        return Process.current()

    def get_by_pid(self, pid: int, machine: Machine | None = None) -> Process | None:
        """
        Find a Process by PID with proper validation against PID reuse.

        IMPORTANT: PIDs are reused by the OS! This method:
        1. Filters by machine (required - PIDs are only unique per machine)
        2. Checks the PID namespace
        3. Validates via psutil that start times match

        Args:
            pid: OS process ID
            machine: Machine instance (defaults to current machine)

        Returns:
            Process if found and validated, None otherwise
        """
        if not PSUTIL_AVAILABLE:
            return None

        machine = machine or Machine.current()

        # Get the actual process start time from OS
        try:
            os_proc = psutil.Process(pid)
            os_start_time = os_proc.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            # Process doesn't exist - any DB record with this PID is stale
            return None

        # Query candidates: same machine, same PID, still RUNNING
        candidates = self.filter(
            machine=machine,
            pid=pid,
            status=Process.StatusChoices.RUNNING,
        ).order_by("-started_at")

        current_pid_namespace = get_current_pid_namespace()
        for candidate in candidates:
            if candidate.get_process_env_value(PROCESS_PID_NAMESPACE_KEY) not in (None, current_pid_namespace):
                continue
            # Validate start time matches (within tolerance)
            if candidate.started_at:
                db_start_time = candidate.started_at.timestamp()
                if abs(db_start_time - os_start_time) < START_TIME_TOLERANCE:
                    return candidate

        return None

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


class Process(ModelWithDeleteAfter, models.Model):
    """
    Tracks a single OS process execution.

    Process represents the actual subprocess spawned to execute a hook.
    One Process can optionally be associated with an ArchiveResult (via OneToOne),
    but Process can also exist standalone for internal operations.

    Follows the unified process lifecycle:
    - queued: Process ready to launch
    - running: Process actively executing
    - exited: Process completed (check exit_code for success/failure)

    Direct Process methods and the abx-dl event projector own these transitions.
    Keeping the DB row as the only lifecycle state makes interrupted subprocess
    recovery observable without reconciling a second in-memory state machine.
    """

    emoji: str = "⚙️"

    class StatusChoices(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        EXITED = "exited", "Exited"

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

    # Primary fields
    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False, unique=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    modified_at = models.DateTimeField(auto_now=True)

    # Machine FK - required (every process runs on a machine)
    machine = models.ForeignKey(
        Machine,
        on_delete=models.CASCADE,
        null=False,
        related_name="process_set",
        help_text="Machine where this process executed",
    )

    # Parent process (optional)
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
        help_text="Parent process that spawned this process",
    )

    # Process type (cli, worker, orchestrator, binary, supervisord)
    process_type = models.CharField(
        max_length=16,
        choices=TypeChoices.choices,
        default=TypeChoices.CLI,
        db_index=True,
        help_text="Type of process (cli, worker, orchestrator, binary, supervisord)",
    )

    # Worker type (only for WORKER processes: crawl, snapshot, archiveresult)
    worker_type = models.CharField(
        max_length=32,
        default="",
        null=False,
        blank=True,
        db_index=True,
        help_text="Worker role name for worker/orchestrator subprocesses",
    )

    # Execution metadata
    pwd = models.CharField(
        max_length=512,
        default="",
        null=False,
        blank=True,
        help_text="Working directory for process execution",
    )
    cmd = models.JSONField(
        default=list,
        null=False,
        blank=True,
        help_text="Command as array of arguments",
    )
    # Reverse lookups are unindexed. Batch them when deleting capture history.
    config_set = models.ForeignKey(
        "ConfigSet",
        null=True,
        blank=True,
        editable=False,
        db_index=False,
        on_delete=models.PROTECT,
        related_name="processes",
    )
    config_set_id: uuid.UUID | None
    env = ProcessEnvField(
        default=dict,
        null=False,
        blank=True,
        help_text="Environment variables for process",
    )
    timeout = models.IntegerField(
        default=120,
        null=False,
        help_text="Timeout in seconds",
    )

    # Process results
    pid = models.IntegerField(
        default=None,
        null=True,
        blank=True,
        help_text="OS process ID",
    )
    exit_code = models.IntegerField(
        default=None,
        null=True,
        blank=True,
        help_text="Process exit code (0 = success)",
    )
    stdout = models.TextField(
        default="",
        null=False,
        blank=True,
        help_text="Standard output from process",
    )
    stderr = models.TextField(
        default="",
        null=False,
        blank=True,
        help_text="Standard error from process",
    )

    # Timing
    started_at = models.DateTimeField(
        default=None,
        null=True,
        blank=True,
        help_text="When process was launched",
    )
    ended_at = models.DateTimeField(
        default=None,
        null=True,
        blank=True,
        help_text="When process completed/terminated",
    )

    # Optional FKs
    binary = models.ForeignKey(
        Binary,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="process_set",
        help_text="Binary used by this process",
    )
    iface = models.ForeignKey(
        NetworkInterface,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="process_set",
        help_text="Network interface used by this process",
    )

    # Optional connection URL (for CDP, sonic, etc.)
    url = models.URLField(
        max_length=2048,
        default=None,
        null=True,
        blank=True,
        help_text="Connection URL (CDP endpoint, sonic server, etc.)",
    )

    # Reverse relation to ArchiveResult (OneToOne from AR side)
    # archiveresult: OneToOneField defined on ArchiveResult model

    # Durable process lifecycle fields
    status = models.CharField(
        max_length=16,
        choices=StatusChoices.choices,
        default=StatusChoices.QUEUED,
        db_index=True,
    )
    retry_at = models.DateTimeField(
        default=timezone.now,
        null=True,
        blank=True,
        db_index=True,
        help_text="When to retry this process",
    )

    machine_id: uuid.UUID
    parent_id: uuid.UUID | None
    binary_id: uuid.UUID | None
    iface_id: uuid.UUID | None
    export_report: dict
    children: models.QuerySet[Process]
    archiveresult: ArchiveResult

    delete_after_final_statuses = (StatusChoices.EXITED,)

    objects = ProcessManager()  # pyright: ignore[reportIncompatibleVariableOverride]

    class Meta(ModelWithDeleteAfter.Meta):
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

    def __str__(self) -> str:
        cmd_str = " ".join(self.cmd[:3]) if self.cmd else "(no cmd)"
        return f"Process[{self.id}] {cmd_str} ({self.status})"

    def save(self, *args, hook_subscribed=None, **kwargs):
        fields = kwargs.get("update_fields")
        if (fields is None or "env" in fields) and "env" in vars(self) and self.config_set_id:
            # Deleting an inherited key requires a complete replacement. History
            # remains available to every other Process sharing the ConfigSet.
            env = self.env
            if not vars(self)["_env_config"].keys() <= env.keys():
                self.config_set = None
                if fields is not None:
                    kwargs["update_fields"] = {*fields, "config_set"}
        from archivebox.api.webhook_events import check_hook_subscriptions

        with check_hook_subscriptions(self, fields, kwargs.get("using") or self._state.db, subscribed=hook_subscribed):
            super().save(*args, **kwargs)

    @classmethod
    def expired_candidates(cls):
        # Exclude protected creators before LIMIT so a full batch of them cannot
        # permanently starve later expired processes.
        return super().expired_candidates().exclude(config_sets__isnull=False)

    def get_process_env_value(self, key):
        # Importer recovery, log paths and retention only need inline keys.
        # Reading the resolved env here would fetch a deferred config_set_id
        # for every owner, even when checking an ordinary running process.
        env = vars(self)["env"] if key in PROCESS_ENV_KEYS and "env" in vars(self) else self.env
        return env.get(key) if isinstance(env, dict) else None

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

    # Properties that delegate to related objects
    @property
    def cmd_version(self) -> str:
        """Get version from associated binary."""
        return self.binary.version if self.binary else ""

    @property
    def bin_abspath(self) -> str:
        """Get absolute path from associated binary."""
        return self.binary.abspath if self.binary else ""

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

    def safe_update(self, update_fields: dict[str, Any], *, refresh: bool = True, extra_filter: dict[str, Any] | None = None) -> bool:
        """
        Compare-and-swap update for short Process scheduler writes.

        Process is not a ModelWithQueue subclass, but its scheduler methods
        still need the same modified_at CAS behavior as
        Crawl/Snapshot/Binary without falling back to save().
        """
        values = dict(update_fields)
        values.setdefault("modified_at", timezone.now())
        queryset = type(self).objects.filter(pk=self.pk, modified_at=self.modified_at)
        if extra_filter:
            queryset = queryset.filter(**extra_filter)
        updated = queryset.update(**values)
        if refresh:
            try:
                self.refresh_from_db()
            except type(self).DoesNotExist:
                pass
        return updated == 1

    def update_and_requeue(self, **kwargs) -> bool:
        """Scheduler-facing wrapper around safe_update()."""
        return self.safe_update(
            dict(kwargs),
            extra_filter={"retry_at": self.retry_at},
        )

    def mark_running(
        self,
        *,
        process_type: str | None = None,
        pwd: str | Path | None = None,
        url: str | None = None,
        worker_type: str = "",
        timeout: int | None = None,
    ) -> None:
        """Record the current process role without changing ownership state elsewhere."""
        updates = ["status", "retry_at", "modified_at"]
        self.status = self.StatusChoices.RUNNING
        self.retry_at = None
        pid_namespace = get_current_pid_namespace()
        if self.get_process_env_value(PROCESS_PID_NAMESPACE_KEY) != pid_namespace:
            self.env = {**self.env, PROCESS_PID_NAMESPACE_KEY: pid_namespace}
            updates.append("env")
        if process_type is not None and self.process_type != process_type:
            self.process_type = process_type
            updates.append("process_type")
        if worker_type and self.worker_type != worker_type:
            self.worker_type = worker_type
            updates.append("worker_type")
        if pwd is not None and self.pwd != str(pwd):
            self.pwd = str(pwd)
            updates.append("pwd")
        if url is not None and self.url != url:
            self.url = url
            updates.append("url")
        if timeout is not None and self.timeout != timeout:
            self.timeout = timeout
            updates.append("timeout")
        self.save(update_fields=updates)

    def heartbeat(self) -> None:
        """Keep a long-lived watcher visible in recent-process monitoring."""
        self.save(update_fields=["modified_at"])

    def mark_exited(self, *, exit_code: int = 0) -> None:
        """Mark a foreground/internal process row exited after command cleanup."""
        if self.status == self.StatusChoices.EXITED and self.exit_code == exit_code:
            return
        self.status = self.StatusChoices.EXITED
        self.exit_code = exit_code
        self.ended_at = self.ended_at or timezone.now()
        self.retry_at = None
        self.save(update_fields=["status", "exit_code", "ended_at", "retry_at", "modified_at"])

    # =========================================================================
    # Process.current() and hierarchy methods
    # =========================================================================

    @classmethod
    def archive_job(cls, worker_type, items, *, machine_id=None, parent_id=None):
        """Construct the same request for a single enqueue or a bulk insert."""
        from django.core.exceptions import ValidationError
        from django.db.models.functions import Now
        from archivebox.storage.cleanup import destination
        from archivebox.workers.archive_jobs import archive_jobs, rescan_command

        job = archive_jobs()[worker_type]
        if not items:
            raise ValueError("An archive job needs work")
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
    def current_readonly(cls) -> Process | None:
        """Return this process's registered identity without registration or probes."""
        if _CURRENT_PROCESS is not None and _CURRENT_PROCESS.pid == os.getpid():
            return _CURRENT_PROCESS
        return None

    @classmethod
    def current(cls) -> Process:
        """
        Get or create the Process record for the current OS process.

        Similar to Machine.current(), this:
        1. Checks cache for existing Process with matching PID
        2. Validates the cached Process is still valid (PID not reused)
        3. Creates new Process if needed

        IMPORTANT: Uses psutil to validate PID hasn't been reused.
        PIDs are recycled by OS, so we compare start times.
        """
        global _CURRENT_PROCESS

        current_pid = os.getpid()

        # This is process identity, not a health check. A live Python process
        # cannot reuse its own PID, and a fork fails current_readonly's PID
        # check. Expiring this cache by modified_at made every call after 60s
        # query the database and touch logs until something else saved the row.
        # Explicit lifecycle/recovery code owns liveness and interface refresh.
        cached = cls.current_readonly()
        if cached is not None:
            return cached
        _CURRENT_PROCESS = None

        machine = Machine.current()
        # Process identity must also work offline. Discovering a fresh interface
        # probes the public IP over DNS/HTTPS, delaying every first CLI/server
        # start. Reuse known attribution here; capture startup and hook services
        # explicitly discover/refresh it before doing network work.
        iface = NetworkInterface.objects.filter(machine=machine).order_by("-modified_at", "-created_at").first()

        # Get actual process start time from OS for validation
        os_start_time = None
        if PSUTIL_AVAILABLE:
            try:
                os_proc = psutil.Process(current_pid)
                os_start_time = os_proc.create_time()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # Try to find existing Process for this PID on this machine
        # Filter by: machine + PID + RUNNING + start time matches
        if os_start_time:
            candidates = cls.objects.filter(
                machine=machine,
                pid=current_pid,
                status=cls.StatusChoices.RUNNING,
            ).order_by("-started_at")

            current_pid_namespace = get_current_pid_namespace()
            existing = next(
                (
                    candidate
                    for candidate in candidates
                    if candidate.get_process_env_value(PROCESS_PID_NAMESPACE_KEY) in (None, current_pid_namespace)
                ),
                None,
            )
            if existing and existing.started_at:
                db_start_time = existing.started_at.timestamp()
                if abs(db_start_time - os_start_time) < START_TIME_TOLERANCE:
                    _CURRENT_PROCESS = existing
                    if existing.iface_id != (iface.pk if iface else None):
                        existing.iface = iface
                        existing.save(update_fields=["iface", "modified_at"])
                    existing.ensure_log_files()
                    return existing

        # No valid existing record - create new one
        parent = cls._find_parent_process(machine)
        process_type = cls._detect_process_type()

        # Use psutil cmdline if available (matches what proc() will validate against)
        # Otherwise fall back to sys.argv
        cmd = sys.argv
        if PSUTIL_AVAILABLE:
            try:
                os_proc = psutil.Process(current_pid)
                cmd = os_proc.cmdline()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        # Use psutil start time if available (more accurate than timezone.now())
        if os_start_time:
            started_at = datetime.fromtimestamp(os_start_time, tz=timezone.get_current_timezone())
        else:
            started_at = timezone.now()

        # Record this process's override once. Later cleanup can run under a
        # different environment, and an empty duration disables retention.
        env = {PROCESS_PID_NAMESPACE_KEY: get_current_pid_namespace()}
        if (delete_after := _environment_config().get("DELETE_AFTER")) is not None:
            env["DELETE_AFTER"] = delete_after.strip() or "0"

        _CURRENT_PROCESS = cls.objects.create(
            machine=machine,
            parent=parent,
            process_type=process_type,
            cmd=cmd,
            env=env,
            pwd=os.getcwd(),
            pid=current_pid,
            started_at=started_at,
            status=cls.StatusChoices.RUNNING,
            iface=iface,
        )
        assert _CURRENT_PROCESS is not None
        _CURRENT_PROCESS.ensure_log_files()
        return _CURRENT_PROCESS

    @classmethod
    def _find_parent_process(cls, machine: Machine | None = None) -> Process | None:
        """
        Find the parent Process record by looking up PPID.

        IMPORTANT: Validates against PID reuse by checking:
        1. Same machine (PIDs are only unique per machine)
        2. Start time matches OS process start time
        3. Process is still RUNNING and recent

        Returns None if parent is not an ArchiveBox process.
        """
        if not PSUTIL_AVAILABLE:
            return None

        ppid = os.getppid()
        machine = machine or Machine.current()

        # Get parent process start time from OS
        try:
            os_parent = psutil.Process(ppid)
            os_parent_start = os_parent.create_time()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return None  # Parent process doesn't exist

        # Find matching Process record
        candidates = cls.objects.filter(
            machine=machine,
            pid=ppid,
            status=cls.StatusChoices.RUNNING,
        ).order_by("-started_at")

        current_pid_namespace = get_current_pid_namespace()
        for candidate in candidates:
            if candidate.get_process_env_value(PROCESS_PID_NAMESPACE_KEY) not in (None, current_pid_namespace):
                continue
            if candidate.started_at:
                db_start_time = candidate.started_at.timestamp()
                time_diff = abs(db_start_time - os_parent_start)
                if time_diff < START_TIME_TOLERANCE:
                    return candidate

        return None  # No matching ArchiveBox parent process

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
            return cls.TypeChoices.UPDATE
        elif "archivebox add" in argv_str:
            if "--bg" in sys.argv:
                return cls.TypeChoices.CLI
            return cls.TypeChoices.ADD
        elif "archivebox search" in argv_str or "archivebox list" in argv_str:
            return cls.TypeChoices.SEARCH
        elif "archivebox run" in argv_str:
            return cls.TypeChoices.ORCHESTRATOR
        elif "archivebox" in argv_str:
            return cls.TypeChoices.CLI
        else:
            return cls.TypeChoices.BINARY

    @classmethod
    def cleanup_stale_running(cls, machine: Machine | None = None) -> int:
        """
        Mark stale RUNNING processes as EXITED in the DB.

        Processes are stale if:
        - Status is RUNNING but OS process no longer exists
        - A bounded HOOK or BINARY process exceeded its timeout plus a small grace margin
        - A process in an unobservable PID namespace is older than PID_REUSE_WINDOW

        Returns count of processes cleaned up.
        """
        cleaned = 0

        # Top-level commands own their lifecycle and may run in another Docker
        # PID namespace while sharing this database. Their takeover helpers
        # validate and finalize them; local psutil cannot do so safely.
        stale = cls.objects.filter(status=cls.StatusChoices.RUNNING).exclude(
            process_type__in=(cls.TypeChoices.SERVER, cls.TypeChoices.ADD, cls.TypeChoices.UPDATE),
        )
        # Numeric PIDs and namespace inodes can coincide on different hosts.
        # Only the local supervisor can establish that a process has exited.
        stale = stale.filter(machine=machine or Machine.current())

        # Close each bounded read before inspecting processes or writing their state.
        for proc in cast(PagedQuerySet, stale.order_by("pk")).paged_iterator(chunk_size=100):
            shares_pid_namespace = proc.shares_pid_namespace
            if shares_pid_namespace and proc.poll() is not None:
                cleaned += 1
                continue

            is_stale = False

            if proc.started_at and proc.process_type in (cls.TypeChoices.HOOK, cls.TypeChoices.BINARY):
                timeout_seconds = max(int(proc.timeout or 0), 0)
                timeout_deadline = proc.started_at + timedelta(seconds=timeout_seconds) + PROCESS_TIMEOUT_GRACE
                if timeout_seconds > 0 and timezone.now() >= timeout_deadline:
                    is_stale = True

            # A locally verified live process can legitimately run for days.
            # Age is only a fallback when its PID namespace cannot be inspected.
            if not is_stale and not shares_pid_namespace and proc.started_at and proc.started_at < timezone.now() - PID_REUSE_WINDOW:
                is_stale = True
            elif not is_stale and shares_pid_namespace and PSUTIL_AVAILABLE and proc.pid is not None:
                # Check if OS process still exists with matching start time
                try:
                    os_proc = psutil.Process(proc.pid)
                    if proc.started_at:
                        db_start = proc.started_at.timestamp()
                        os_start = os_proc.create_time()
                        if abs(db_start - os_start) > START_TIME_TOLERANCE:
                            is_stale = True  # PID reused by different process
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    is_stale = True  # Process no longer exists

            if is_stale:
                proc.mark_exited(
                    exit_code=proc.exit_code if proc.exit_code is not None else _default_exit_code_for_unowned_process(proc.process_type),
                )
                cleaned += 1

        return cleaned

    # =========================================================================
    # Tree traversal properties
    # =========================================================================

    @property
    def root(self) -> Process:
        """Get the root process (CLI command) of this hierarchy."""
        proc = self
        while proc.parent_id:
            proc = proc.parent
        return proc

    @property
    def ancestors(self) -> list[Process]:
        """Get all ancestor processes from parent to root."""
        ancestors = []
        proc = self.parent
        while proc:
            ancestors.append(proc)
            proc = proc.parent
        return ancestors

    @property
    def depth(self) -> int:
        """Get depth in the process tree (0 = root)."""
        return len(self.ancestors)

    def get_descendants(self, include_self: bool = False):
        """Get all descendant processes recursively."""
        if include_self:
            pks = [self.pk]
        else:
            pks = []

        children = list(self.children.values_list("pk", flat=True))
        while children:
            pks.extend(children)
            children = list(Process.objects.filter(parent_id__in=children).values_list("pk", flat=True))

        return Process.objects.filter(pk__in=pks)

    # =========================================================================
    # Validated psutil access via .proc property
    # =========================================================================

    @property
    def shares_pid_namespace(self) -> bool:
        machine = _CURRENT_MACHINE or Machine.current_readonly(fields=("id", "guid"))
        if machine is None or self.machine_id != machine.id:
            return False
        recorded_namespace = self.get_process_env_value(PROCESS_PID_NAMESPACE_KEY)
        return recorded_namespace in (None, get_current_pid_namespace())

    @property
    def proc(self) -> psutil.Process | None:
        """
        Get validated psutil.Process for this record.

        Returns psutil.Process ONLY if:
        1. Process with this PID exists in OS
        2. OS process start time matches our started_at (within tolerance)
        3. Process is on current machine

        Returns None if:
        - PID doesn't exist (process exited)
        - PID was reused by a different process (start times don't match)
        - We're on a different machine than where process ran
        - psutil is not available

        This prevents accidentally matching a stale/recycled PID.
        """
        if not PSUTIL_AVAILABLE:
            return None

        if not self.shares_pid_namespace:
            return None

        # Can't get psutil.Process if we don't have a PID
        if not self.pid:
            return None

        # Can't validate processes on other machines
        machine = Machine.current_readonly(fields=("id", "guid"))
        if machine is None or self.machine_id != machine.id:
            return None

        try:
            os_proc = psutil.Process(self.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return None  # Process no longer exists

        # Validate start time matches to prevent PID reuse confusion
        if self.started_at:
            try:
                os_start_time = os_proc.create_time()
            except psutil.NoSuchProcess:
                return None
            db_start_time = self.started_at.timestamp()

            if abs(os_start_time - db_start_time) > START_TIME_TOLERANCE:
                # PID has been reused by a different process!
                return None

        # Optionally validate command matches (extra safety)
        if self.cmd:
            try:
                os_cmdline = os_proc.cmdline()
                if os_cmdline and self.cmd:
                    db_binary = self.cmd[0] if self.cmd else ""
                    if db_binary:
                        db_binary_name = Path(db_binary).name
                        cmd_matches = any(arg == db_binary or Path(arg).name == db_binary_name for arg in os_cmdline if arg)
                        if not cmd_matches:
                            return None  # Different command, PID reused
            except (psutil.AccessDenied, psutil.ZombieProcess):
                pass  # Can't check cmdline, trust start time match
            except psutil.NoSuchProcess:
                # A concurrent waiter can reap the child after the start-time
                # match. Only a still-present process can be a candidate here.
                return None

        return os_proc

    @property
    def is_running(self) -> bool:
        """
        Check if process is currently running via psutil.

        More reliable than checking status field since it validates
        the actual OS process exists and matches our record.
        """
        if not self.shares_pid_namespace:
            return self.status == self.StatusChoices.RUNNING

        proc = self.proc
        if proc is None:
            return False
        try:
            # Treat zombies as not running (they should be reaped)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return False
        except Exception:
            pass
        return proc.is_running()

    def is_alive(self) -> bool:
        """
        Alias for is_running, for compatibility with subprocess.Popen API.
        """
        return self.is_running

    def get_memory_info(self) -> dict | None:
        """Get memory usage if process is running."""
        proc = self.proc
        if proc:
            try:
                mem = proc.memory_info()
                return {"rss": mem.rss, "vms": mem.vms}
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return None

    def get_cpu_percent(self) -> float | None:
        """Get CPU usage percentage if process is running."""
        proc = self.proc
        if proc:
            try:
                return proc.cpu_percent(interval=0.1)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return None

    def get_children_pids(self) -> list[int]:
        """Get PIDs of child processes from OS (not DB)."""
        proc = self.proc
        if proc:
            try:
                return [child.pid for child in proc.children(recursive=True)]
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return []

    # =========================================================================
    # Lifecycle methods (launch, kill, poll, wait)
    # =========================================================================

    @property
    def stdout_file(self) -> Path | None:
        """Path to the exact hook log, or the legacy process runtime log."""
        recorded = self.get_process_env_value(PROCESS_STDOUT_FILE_KEY)
        if isinstance(recorded, str) and recorded:
            return Path(recorded)
        runtime_dir = self.runtime_dir
        return runtime_dir / "stdout.log" if runtime_dir else None

    @property
    def stderr_file(self) -> Path | None:
        """Path to the exact hook log, or the legacy process runtime log."""
        recorded = self.get_process_env_value(PROCESS_STDERR_FILE_KEY)
        if isinstance(recorded, str) and recorded:
            return Path(recorded)
        runtime_dir = self.runtime_dir
        return runtime_dir / "stderr.log" if runtime_dir else None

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

    def tail_stdout(self, lines: int = 50, follow: bool = False):
        """
        Tail stdout log file (like `tail` or `tail -f`).

        Args:
            lines: Number of lines to show (default 50)
            follow: If True, follow the file and yield new lines as they appear

        Yields:
            Lines from stdout
        """
        if not self.stdout_file or not self.stdout_file.exists():
            return

        if follow:
            # Follow mode - yield new lines as they appear (tail -f)
            import time

            with open(self.stdout_file) as f:
                # Seek to end minus roughly 'lines' worth of bytes
                f.seek(0, 2)  # Seek to end
                file_size = f.tell()
                # Rough estimate: 100 bytes per line
                seek_pos = max(0, file_size - (lines * 100))
                f.seek(seek_pos)

                # Skip partial line if we seeked to middle
                if seek_pos > 0:
                    f.readline()

                # Yield existing lines
                for line in f:
                    yield line.rstrip("\n")

                # Now follow for new lines
                while True:
                    line = f.readline()
                    if line:
                        yield line.rstrip("\n")
                    else:
                        time.sleep(0.1)  # Wait before checking again
        else:
            # Just get last N lines (tail -n)
            try:
                content = self.stdout_file.read_text()
                for line in content.splitlines()[-lines:]:
                    yield line
            except Exception:
                return

    def tail_stderr(self, lines: int = 50, follow: bool = False):
        """
        Tail stderr log file (like `tail` or `tail -f`).

        Args:
            lines: Number of lines to show (default 50)
            follow: If True, follow the file and yield new lines as they appear

        Yields:
            Lines from stderr
        """
        if not self.stderr_file or not self.stderr_file.exists():
            return

        if follow:
            # Follow mode - yield new lines as they appear (tail -f)
            import time

            with open(self.stderr_file) as f:
                # Seek to end minus roughly 'lines' worth of bytes
                f.seek(0, 2)  # Seek to end
                file_size = f.tell()
                # Rough estimate: 100 bytes per line
                seek_pos = max(0, file_size - (lines * 100))
                f.seek(seek_pos)

                # Skip partial line if we seeked to middle
                if seek_pos > 0:
                    f.readline()

                # Yield existing lines
                for line in f:
                    yield line.rstrip("\n")

                # Now follow for new lines
                while True:
                    line = f.readline()
                    if line:
                        yield line.rstrip("\n")
                    else:
                        time.sleep(0.1)  # Wait before checking again
        else:
            # Just get last N lines (tail -n)
            try:
                content = self.stderr_file.read_text()
                for line in content.splitlines()[-lines:]:
                    yield line
            except Exception:
                return

    def pipe_stdout(self, lines: int = 10, follow: bool = True):
        """
        Pipe stdout to sys.stdout.

        Args:
            lines: Number of initial lines to show
            follow: If True, follow the file and print new lines as they appear
        """
        import sys

        for line in self.tail_stdout(lines=lines, follow=follow):
            print(line, file=sys.stdout, flush=True)

    def pipe_stderr(self, lines: int = 10, follow: bool = True):
        """
        Pipe stderr to sys.stderr.

        Args:
            lines: Number of initial lines to show
            follow: If True, follow the file and print new lines as they appear
        """
        import sys

        for line in self.tail_stderr(lines=lines, follow=follow):
            print(line, file=sys.stderr, flush=True)

    def ensure_log_files(self) -> None:
        """Ensure stdout/stderr log files exist for this process."""
        runtime_dir = self.runtime_dir
        if not runtime_dir:
            return
        try:
            runtime_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        try:
            if self.stdout_file:
                self.stdout_file.parent.mkdir(parents=True, exist_ok=True)
                self.stdout_file.touch(exist_ok=True)
            if self.stderr_file:
                self.stderr_file.parent.mkdir(parents=True, exist_ok=True)
                self.stderr_file.touch(exist_ok=True)
        except OSError:
            return

    def _build_env(self) -> dict:
        """Build environment dict for subprocess, merging stored env with system."""
        import json

        env = os.environ.copy()

        # Convert all values to strings for subprocess.Popen
        if self.env:
            for key, value in self.env.items():
                if value is None:
                    continue
                elif isinstance(value, str):
                    env[key] = value  # Already a string, use as-is
                elif isinstance(value, bool):
                    env[key] = "True" if value else "False"
                elif isinstance(value, (int, float)):
                    env[key] = str(value)
                else:
                    # Lists, dicts, etc. - serialize to JSON
                    env[key] = json.dumps(value, default=str)

        return env

    def launch(self, background: bool = False, cwd: str | None = None, *, stdin: bytes | None = None) -> Process:
        """
        Spawn the subprocess and update this Process record.

        Args:
            background: If True, don't wait for completion (for daemons/bg hooks)
            cwd: Working directory for the subprocess (defaults to self.pwd)
            stdin: Input bytes for a foreground process; communicate closes the pipe.

        Returns:
            self (updated with pid, started_at, etc.)
        """
        import subprocess

        if background and stdin is not None:
            raise ValueError("stdin requires a foreground Process.launch()")

        # Validate pwd is set (required for output files)
        if not self.pwd:
            raise ValueError("Process.pwd must be set before calling launch()")

        # Use provided cwd or default to pwd
        working_dir = cwd or self.pwd

        stdout_path = self.stdout_file
        stderr_path = self.stderr_file
        if stdout_path:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
        if stderr_path:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
        if stdout_path is None or stderr_path is None:
            raise RuntimeError("Process log paths could not be determined")

        with open(stdout_path, "a") as out, open(stderr_path, "a") as err:
            proc = subprocess.Popen(
                self.cmd,
                cwd=working_dir,
                stdout=out,
                stderr=err,
                stdin=subprocess.PIPE if stdin is not None else None,
                env=self._build_env(),
            )

            # Get accurate start time from psutil if available
            if PSUTIL_AVAILABLE:
                try:
                    ps_proc = psutil.Process(proc.pid)
                    self.started_at = datetime.fromtimestamp(
                        ps_proc.create_time(),
                        tz=timezone.get_current_timezone(),
                    )
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    self.started_at = timezone.now()
            else:
                self.started_at = timezone.now()

            self.pid = proc.pid
            self.status = self.StatusChoices.RUNNING
            self.save()

            if not background:
                try:
                    if stdin is None:
                        proc.wait(timeout=self.timeout)
                    else:
                        # communicate writes while the child reads, avoiding a full
                        # pipe deadlock for serialized webhook input larger than 64K.
                        proc.communicate(input=stdin, timeout=self.timeout)
                    self.exit_code = proc.returncode
                except subprocess.TimeoutExpired:
                    import signal

                    proc.kill()
                    if stdin is None:
                        proc.wait()
                    else:
                        proc.communicate()
                    self.exit_code = 128 + signal.SIGKILL

                self.ended_at = timezone.now()
                if stdout_path.exists():
                    self.stdout = stdout_path.read_text(errors="replace")
                if stderr_path.exists():
                    self.stderr = stderr_path.read_text(errors="replace")
                self.status = self.StatusChoices.EXITED
                self.save()

        return self

    def kill(self, signal_num: int = 15) -> bool:
        """
        Kill this process and update status.

        Uses self.proc for safe killing - only kills if PID matches
        our recorded process (prevents killing recycled PIDs).

        Args:
            signal_num: Signal to send (default SIGTERM=15)

        Returns:
            True if killed successfully, False otherwise
        """
        if not self.shares_pid_namespace:
            return False

        # Use validated psutil.Process to ensure we're killing the right process
        proc = self.proc
        if proc is None:
            # Process doesn't exist or PID was recycled - just update status
            if self.status != self.StatusChoices.EXITED:
                self.status = self.StatusChoices.EXITED
                self.ended_at = self.ended_at or timezone.now()
                self.save()
            return False

        try:
            # Safe to kill - we validated it's our process via start time match
            proc.send_signal(signal_num)

            # Update our record
            # Use standard Unix convention: 128 + signal number
            self.exit_code = 128 + signal_num
            self.ended_at = timezone.now()
            self.status = self.StatusChoices.EXITED
            self.save()

            return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError):
            # Process already exited between proc check and kill
            self.status = self.StatusChoices.EXITED
            self.ended_at = self.ended_at or timezone.now()
            self.save()
            return False

    def poll(self) -> int | None:
        """
        Check if process has exited and update status if so.

        Cleanup when process exits:
        - Copy stdout/stderr to DB (keep files for debugging)
        - Delete PID file

        Returns:
            exit_code if exited, None if still running
        """
        if self.status == self.StatusChoices.EXITED:
            if self.exit_code == -1:
                self.exit_code = 137
                self.save(update_fields=["exit_code"])
            return self.exit_code

        if not self.is_running:
            # Reap child process if it's a zombie (best-effort)
            proc = self.proc
            reaped_exit_code = None
            if proc is not None:
                try:
                    reaped_exit_code = proc.wait(timeout=0.001)
                except Exception:
                    pass
            # A CLI child can persist its failure before exiting. This caller's
            # instance predates that update, so reread the durable result only
            # after exit instead of overwriting it with the default success code.
            self.refresh_from_db(fields=["status", "exit_code", "ended_at"])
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
                if self.stdout_file and self.stdout_file.exists():
                    self.stdout = self.stdout_file.read_text(errors="replace")
                if self.stderr_file and self.stderr_file.exists():
                    self.stderr = self.stderr_file.read_text(errors="replace")

            if self.exit_code is None:
                self.exit_code = (
                    reaped_exit_code if reaped_exit_code is not None else _default_exit_code_for_unowned_process(self.process_type)
                )
            if self.exit_code == -1:
                self.exit_code = 137
            self.ended_at = self.ended_at or timezone.now()
            self.status = self.StatusChoices.EXITED
            # Another lifecycle writer may have cleared related rows since
            # this instance was loaded. Persist only the exit transition.
            self.save(update_fields=["stdout", "stderr", "exit_code", "ended_at", "status", "modified_at"])
            return self.exit_code

        return None  # Still running

    def wait(self, timeout: int | None = None) -> int:
        """
        Wait for process to exit, polling periodically.

        Args:
            timeout: Max seconds to wait (None = use self.timeout)

        Returns:
            exit_code

        Raises:
            TimeoutError if process doesn't exit in time
        """
        from archivebox.config.constants import CONSTANTS

        timeout = timeout or self.timeout
        if self.process_type == self.TypeChoices.HOOK:
            timeout = min(int(timeout), int(CONSTANTS.MAX_HOOK_RUNTIME_SECONDS))
        start = time.time()

        while True:
            exit_code = self.poll()
            if exit_code is not None:
                return exit_code

            if time.time() - start > timeout:
                raise TimeoutError(f"Process {self.id} did not exit within {timeout}s")

            time.sleep(0.1)

    def terminate(self, graceful_timeout: float = 5.0) -> bool:
        """
        Gracefully terminate process: SIGTERM → wait → SIGKILL.

        This consolidates SIGTERM/SIGKILL logic used by:
        - workers/management/commands/runner_watch.py
        - workers/pid_utils.py stop_worker()
        - supervisord_util.py stop_existing_supervisord_process()

        Args:
            graceful_timeout: Seconds to wait after SIGTERM before SIGKILL

        Returns:
            True if process was terminated, False if already dead
        """
        import signal

        proc = self.proc
        if proc is None:
            # Already dead - just update status
            if self.status != self.StatusChoices.EXITED:
                self.status = self.StatusChoices.EXITED
                self.ended_at = self.ended_at or timezone.now()
                self.save()
            return False

        try:
            # Step 1: Send SIGTERM for graceful shutdown
            proc.terminate()

            # Step 2: Wait for graceful exit
            try:
                exit_status = proc.wait(timeout=graceful_timeout)
                # Process exited gracefully
                # psutil.Process.wait() returns the exit status
                self.exit_code = exit_status if exit_status is not None else 0
                self.status = self.StatusChoices.EXITED
                self.ended_at = timezone.now()
                self.save()
                return True
            except psutil.TimeoutExpired:
                pass  # Still running, need to force kill

            # Step 3: Force kill with SIGKILL
            proc.kill()
            proc.wait(timeout=2)

            # Use standard Unix convention: 128 + signal number
            self.exit_code = 128 + signal.SIGKILL
            self.status = self.StatusChoices.EXITED
            self.ended_at = timezone.now()
            self.save()
            return True

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            # Process already dead
            self.status = self.StatusChoices.EXITED
            self.ended_at = self.ended_at or timezone.now()
            self.save()
            return False

    def kill_tree(self, graceful_timeout: float = 2.0) -> int:
        """
        Kill this process and all its children (OS children, not DB children) in parallel.

        Uses parallel polling approach - sends SIGTERM to all processes at once,
        then polls all simultaneously with individual deadline tracking.

        This consolidates child-killing logic used by:
        - core/takeover_util.py
        - supervisord_util.py stop_existing_supervisord_process()

        Args:
            graceful_timeout: Seconds to wait after SIGTERM before SIGKILL

        Returns:
            Number of processes killed (including self)
        """
        import signal
        import os

        if not self.shares_pid_namespace:
            return 0

        killed_count = 0
        used_sigkill = False
        proc = self.proc
        if proc is None:
            # Already dead
            if self.status != self.StatusChoices.EXITED:
                self.status = self.StatusChoices.EXITED
                self.ended_at = self.ended_at or timezone.now()
                self.save()
            return 0

        try:
            # Phase 1: Get all children and send SIGTERM to entire tree in parallel
            children = proc.children(recursive=True)
            deadline = time.time() + graceful_timeout

            # Send SIGTERM to all children first (non-blocking)
            for child in children:
                try:
                    os.kill(child.pid, signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    pass

            # Send SIGTERM to parent
            try:
                os.kill(proc.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass

            # Phase 2: Poll all processes in parallel
            all_procs = children + [proc]
            still_running = {p.pid for p in all_procs}

            while still_running and time.time() < deadline:
                time.sleep(0.1)

                for pid in list(still_running):
                    try:
                        # Check if process exited
                        os.kill(pid, 0)  # Signal 0 checks if process exists
                    except (OSError, ProcessLookupError):
                        # Process exited
                        still_running.remove(pid)
                        killed_count += 1

            # Hook subprocesses can start in separate sessions while the
            # runner handles SIGTERM. Include them before killing the owner
            # reparents them and prevents the replacement from finding them.
            if still_running:
                targets = {child.pid: child for child in children if child.pid in still_running}
                try:
                    late_children = proc.children(recursive=True)
                    if proc.is_running():
                        targets.update((child.pid, child) for child in late_children)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
                if proc.pid in still_running:
                    targets[proc.pid] = proc
                for target in targets.values():
                    try:
                        target.kill()
                        killed_count += 1
                        used_sigkill = True
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass

            # Update self status
            if used_sigkill:
                self.exit_code = 128 + signal.SIGKILL
            else:
                self.exit_code = 128 + signal.SIGTERM if killed_count > 0 else 0
            self.status = self.StatusChoices.EXITED
            self.ended_at = timezone.now()
            self.save()

            return killed_count

        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            # Process tree already dead
            self.status = self.StatusChoices.EXITED
            self.ended_at = self.ended_at or timezone.now()
            self.save()
            return killed_count

    def kill_children_db(self) -> int:
        """
        Kill all DB-tracked child processes (via parent FK).

        Different from kill_tree() which uses OS children.
        This kills processes created via Process.create(parent=self).

        Returns:
            Number of child Process records killed
        """
        killed = 0
        for child in self.children.filter(status=self.StatusChoices.RUNNING):
            if child.terminate():
                killed += 1
        return killed

    # =========================================================================
    # Class methods for querying processes
    # =========================================================================

    @classmethod
    def get_running(cls, process_type: str | None = None, machine: Machine | None = None) -> QuerySet[Process]:
        """
        Get all running processes, optionally filtered by type.

        Replaces:
        - workers/pid_utils.py get_all_worker_pids()
        - workers/orchestrator.py get_total_worker_count()

        Args:
            process_type: Filter by TypeChoices (e.g., 'worker', 'hook')
            machine: Filter by machine (defaults to current)

        Returns:
            QuerySet of running Process records
        """
        machine = machine or Machine.current()
        qs = cls.objects.filter(
            machine=machine,
            status=cls.StatusChoices.RUNNING,
        )
        if process_type:
            qs = qs.filter(process_type=process_type)
        return qs

    @classmethod
    def get_running_count(cls, process_type: str | None = None, machine: Machine | None = None) -> int:
        """
        Get count of running processes.

        Replaces:
        - workers/pid_utils.py get_running_worker_count()
        """
        return cls.get_running(process_type=process_type, machine=machine).count()

    @classmethod
    def stop_all(cls, process_type: str | None = None, machine: Machine | None = None, graceful: bool = True) -> int:
        """
        Stop all running processes of a given type.

        Args:
            process_type: Filter by TypeChoices
            machine: Filter by machine
            graceful: If True, use terminate() (SIGTERM→SIGKILL), else kill()

        Returns:
            Number of processes stopped
        """
        stopped = 0
        for proc in cls.get_running(process_type=process_type, machine=machine):
            if graceful:
                if proc.terminate():
                    stopped += 1
            else:
                if proc.kill():
                    stopped += 1
        return stopped

    @classmethod
    def get_next_worker_id(cls, process_type: str = "worker", machine: Machine | None = None) -> int:
        """
        Get the next available worker ID for spawning new workers.

        Replaces workers/pid_utils.py get_next_worker_id().
        Simply returns count of running workers of this type.

        Args:
            process_type: Worker type to count
            machine: Machine to scope query

        Returns:
            Next available worker ID (0-indexed)
        """
        return cls.get_running_count(process_type=process_type, machine=machine)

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

        from archivebox.workers.archive_jobs import archive_jobs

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
            if not proc.is_running:
                proc.mark_exited(
                    exit_code=proc.exit_code if proc.exit_code is not None else _default_exit_code_for_unowned_process(proc.process_type),
                )
                cleaned += 1
                continue

            # Transfers and account deletions own their exit status. Marking a
            # live job as orphaned can admit a second writer to the same files
            # while the first is still moving or removing them.
            if proc.process_type == cls.TypeChoices.WORKER and proc.worker_type in archive_jobs():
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
                exit_code=proc.exit_code if proc.exit_code is not None else _default_exit_code_for_unowned_process(proc.process_type),
            )
            cleaned += 1

        if cleaned:
            rprint(f"[yellow]🧹 Cleaned up {cleaned} orphaned worker/hook process record(s)[/yellow]")
        return cleaned


class ConfigSetQuerySet(models.QuerySet):
    # Bulk paths bypass Model.save(), including upserts that rewrite history.
    def update(self, **kwargs):
        raise ValueError("ConfigSet is append-only")

    def delete(self):
        raise ValueError("ConfigSet is append-only")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValueError("ConfigSet is append-only")

    def bulk_create(self, objs, *args, **kwargs):
        raise ValueError("ConfigSet is append-only")


class ConfigSet(models.Model):
    """Configuration overrides recorded by a process."""

    id = CompactUUIDField(primary_key=True, default=uuid7, editable=False)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    created_from_label = models.CharField(max_length=64)
    # ArchiveBox models use compact UUIDs while Django users have integer IDs.
    created_from_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, blank=True, db_index=False)
    created_from_id = models.CharField(max_length=64, null=True, blank=True)
    created_from = GenericForeignKey("created_from_type", "created_from_id")
    process = models.ForeignKey(Process, on_delete=models.PROTECT, related_name="config_sets", editable=False)
    config = models.JSONField(default=dict, blank=True)
    # Null, false, zero and an empty string can all be deliberate overrides.
    removed_keys = models.JSONField(default=list, blank=True)

    parent_id: uuid.UUID | None
    created_from_type_id: int | None
    process_id: uuid.UUID

    objects = ConfigSetQuerySet.as_manager()
    source_models = (
        settings.AUTH_USER_MODEL,
        "machine.Machine",
        "machine.Process",
        "personas.Persona",
        "crawls.CrawlSchedule",
        "crawls.Crawl",
        "core.Snapshot",
    )

    class Meta:
        # Reverse FK operations such as children.add() use the base manager.
        base_manager_name = "objects"
        indexes = [models.Index(fields=["created_from_type", "created_from_id"])]

    @property
    def machine(self) -> Machine:
        return self.process.machine

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("ConfigSet is append-only")
        if not self.created_from_label.strip():
            raise ValueError("ConfigSet requires a source label")
        # Requiring an existing parent also rules out cyclic inserts in one
        # transaction when FK checks are deferred until commit.
        if self.parent_id is not None and not ConfigSet.objects.filter(pk=self.parent_id).exists():
            raise ValueError("ConfigSet requires a saved parent")
        if self.created_from_type_id is not None or self.created_from_id is not None:
            source = self.created_from
            if source is None or source._state.adding or source._meta.label not in self.source_models:
                raise ValueError("ConfigSet requires a saved configuration source")
        if not isinstance(self.config, dict) or not isinstance(self.removed_keys, list):
            raise ValueError("ConfigSet requires a config dictionary and a list of removed keys")
        if any(not isinstance(key, str) or key in self.config for key in self.removed_keys):
            raise ValueError("Removed config keys must be strings absent from the overrides")
        # Attribution belongs to the writer, even if the source is a different
        # process. Register lazily so constructing an instance never writes.
        self.process = Process.current()
        self.config = {key: value for key, value in self.config.items() if not is_sensitive_config_key(key)}
        kwargs["force_insert"] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("ConfigSet is append-only")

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

    @staticmethod
    def overrides(config, inherited):
        # Python equality alone loses changes like true -> 1.
        return {
            key: value
            for key, value in config.items()
            if key not in inherited or json.dumps(value, sort_keys=True) != json.dumps(inherited[key], sort_keys=True)
        }

    @classmethod
    def from_config(cls, config: dict, *, created_from_label: str, created_from=None, parent: ConfigSet | None = None) -> ConfigSet:
        """Record only the differences from a complete, resolved parent configuration."""
        inherited = parent.get_config() if parent is not None else {}
        return cls.objects.create(
            parent=parent,
            created_from_label=created_from_label,
            created_from=created_from,
            config=cls.overrides(config, inherited),
            removed_keys=sorted(inherited.keys() - config.keys()),
        )

    def get_config(self) -> dict:
        """Resolve historical values without consulting live settings or defaults."""
        # Read saved values because callers may have edited a dict in memory.
        db = connections[self._state.db or "default"]
        # One query for any depth. Cast JSON to text so SQLite and PostgreSQL
        # return the same values even when a driver handles JSONB natively.
        with db.cursor() as cursor:
            cursor.execute(
                """
                WITH RECURSIVE parents(id, parent_id, depth) AS (
                    SELECT id, parent_id, 0 FROM machine_configset WHERE id = %s
                    UNION ALL
                    SELECT c.id, c.parent_id, p.depth + 1
                    FROM machine_configset c JOIN parents p ON c.id = p.parent_id
                )
                SELECT CAST(c.config AS text), CAST(c.removed_keys AS text)
                FROM parents p JOIN machine_configset c ON c.id = p.id
                ORDER BY p.depth DESC
                """,
                [self._meta.pk.get_db_prep_value(self.pk, db)],
            )
            rows = cursor.fetchall()
        if not rows:
            raise ConfigSet.DoesNotExist(self.pk)
        config = {}
        for overrides, removed_keys in rows:
            for key in json.loads(removed_keys):
                config.pop(key, None)
            config.update(json.loads(overrides))
        return config
