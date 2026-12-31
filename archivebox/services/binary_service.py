from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from itertools import batched
from typing import Any, ClassVar

from asgiref.sync import sync_to_async
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent
from abxpkg.config import load_derived_cache, resolve_env_projection
from abxpkg.exceptions import BinaryInstallError
from abxbus import BaseEvent, EventBus
from django_abxbus import Projection


class ArchiveBoxBinaryService(Projection):
    """Preserve ArchiveBox's legacy Binary Process rows around abxpkg requests."""

    LISTENS_TO = [BinaryRequestEvent, BinaryEvent]
    EMITS: ClassVar[list[type[BaseEvent]]] = []

    def __init__(self, bus: EventBus, *, crawl: bool = False):
        super().__init__(bus)
        self.crawl = crawl
        self.installed: set[tuple[str, str, str, str]] | None = None
        self.process_ids_by_request_id: dict[str, str] = {}
        self.install_error: BinaryInstallError | None = None
        # Explicit install and queue requests have their own lifecycle. During
        # a crawl, abxpkg first validates the actual local tool. Reusing that
        # installation must not manufacture another install process.
        if not crawl:
            self.bus.on(BinaryRequestEvent, self.on_BinaryRequestEvent__project_process)
        self.bus.on(BinaryRequestEvent, self.on_BinaryRequestEvent__schedule_missing_finalize)
        self.bus.on(BinaryEvent, self.on_BinaryEvent__finalize_process)

    async def on_BinaryRequestEvent__project_process(self, request: BinaryRequestEvent) -> None:
        from archivebox.machine.models import Machine, Process
        from django_machine_process.models import canonical_binary_name

        machine = await sync_to_async(Machine.current, thread_sensitive=True)()
        binary_name = canonical_binary_name(request.name)
        if not binary_name:
            return
        binary = await self._get_or_create_binary(machine, binary_name, request)
        started_at = datetime.fromisoformat(request.event_started_at) if request.event_started_at else timezone.now()
        output_dir = self._process_output_dir(binary, request)
        await sync_to_async(output_dir.mkdir, thread_sensitive=True)(parents=True, exist_ok=True)
        process = await Process.objects.acreate(
            machine=machine,
            iface=None,
            process_type=Process.TypeChoices.BINARY,
            worker_type="",
            pwd=str(output_dir),
            cmd=self._process_cmd(request),
            env={},
            timeout=int(request.event_timeout or request.install_timeout or 600),
            pid=None,
            url=None,
            started_at=started_at,
            ended_at=None,
            stdout="",
            stderr="",
            exit_code=None,
            status=Process.StatusChoices.RUNNING,
            retry_at=None,
            binary=binary,
        )
        self.process_ids_by_request_id[request.event_id] = str(process.id)

    async def on_BinaryEvent__finalize_process(self, event: BinaryEvent) -> None:
        from archivebox.machine.models import Binary, Machine, Process
        from django_machine_process.models import canonical_binary_name

        request = await self.find_ancestor(event, BinaryRequestEvent)
        request = request if isinstance(request, BinaryRequestEvent) else None
        binary_name = canonical_binary_name(event.name)
        if self.crawl and request is not None:
            # One read per crawl, solely for DB projection. The resolver still
            # owns cache invalidation, overrides, versions and executable paths.
            if self.installed is None:
                machine = await sync_to_async(Machine.current, thread_sensitive=True)()
                rows = Binary.objects.filter(machine=machine, status=Binary.StatusChoices.INSTALLED, retry_at=None)
                self.installed = {row async for row in rows.values_list("name", "abspath", "version", "sha256")}
            if (binary_name, resolve_env_projection(event.abspath), event.version, event.sha256) in self.installed:
                return
            await self.on_BinaryRequestEvent__project_process(request)
        if request is None:
            return
        process_id = self.process_ids_by_request_id.get(request.event_id, "")
        if not process_id:
            return
        process = await Process.objects.filter(id=process_id).select_related("binary").afirst()
        if process is None:
            return
        binary = process.binary
        if binary is not None and binary_name:
            binary.abspath = event.abspath
            if event.version:
                binary.version = str(event.version)
            if event.sha256:
                binary.sha256 = str(event.sha256)
            binary.binproviders = event.binproviders or binary.binproviders
            binary.binprovider = event.binprovider or binary.binprovider
            binary.status = Binary.StatusChoices.INSTALLED
            binary.retry_at = None
            try:
                await sync_to_async(self._save_resolved_binary, thread_sensitive=True)(binary)
                if self.installed is not None:
                    self.installed.add((binary.name, binary.abspath, binary.version, binary.sha256))
            except Exception as error:
                await self._finalize_missing_process(request, error=f"{type(error).__name__}: {error}")
                raise
        process.ended_at = timezone.now()
        process.stdout = json.dumps(self._binary_event_json(event, binary)) + "\n"
        process.stderr = ""
        process.exit_code = 0
        process.status = Process.StatusChoices.EXITED
        await process.asave(update_fields=["ended_at", "stdout", "stderr", "exit_code", "status", "modified_at"])
        self.process_ids_by_request_id.pop(request.event_id, None)
        if binary is not None:
            await sync_to_async(self._write_binary_index, thread_sensitive=True)(binary, process, Path(process.pwd))

    @staticmethod
    def _save_resolved_binary(binary) -> None:
        from archivebox.machine.models import Binary, Process
        from archivebox.misc.db import sqlite_immediate_transaction_mode

        # Strip only abxpkg's env/bin indirection. Resolving every symlink
        # would discard Python virtualenv identity and argv[0]-based launchers.
        binary.abspath = resolve_env_projection(binary.abspath)
        # A subprocess cache projection or an earlier request may already have
        # recorded this exact installation while this queue row was unresolved.
        # Coalesce that identity atomically, retaining the claimed queue ID and
        # every Process and health counter. Different paths/versions/hashes are
        # different installations and must retain their historical provenance.
        # SQLite ignores select_for_update(). Reserve the writer before
        # reading duplicates so a concurrent edit cannot invalidate our
        # snapshot between that read and the installation update.
        with sqlite_immediate_transaction_mode("default"), transaction.atomic():
            duplicates = (
                Binary.objects.select_for_update()
                .filter(
                    machine_id=binary.machine_id,
                    name=binary.name,
                    version=binary.version,
                    sha256=binary.sha256,
                )
                .exclude(pk=binary.pk)
            )
            for duplicate in duplicates:
                # Older releases stored both the public projection and its
                # launcher. Repair those rows without merging other installs.
                if not duplicate.abspath or resolve_env_projection(duplicate.abspath) != binary.abspath:
                    continue
                Process.objects.filter(binary=duplicate).update(binary=binary)
                Binary.objects.filter(pk=binary.pk).update(
                    num_uses_succeeded=F("num_uses_succeeded") + duplicate.num_uses_succeeded,
                    num_uses_failed=F("num_uses_failed") + duplicate.num_uses_failed,
                )
                duplicate.delete()
            binary.save(update_fields=["abspath", "version", "sha256", "binproviders", "binprovider", "status", "retry_at", "modified_at"])

    async def _get_or_create_binary(self, machine, binary_name: str, request: BinaryRequestEvent):
        from archivebox.machine.models import Binary

        binary_id = str(request.extra_context.get("binary_id") or "")
        if binary_id:
            binary = await Binary.objects.filter(id=binary_id).afirst()
            if binary is not None:
                return binary
        binary = await Binary.objects.filter(machine=machine, name=binary_name).order_by("-modified_at").afirst()
        if binary is not None:
            return binary
        return await Binary.objects.acreate(
            machine=machine,
            name=binary_name,
            binproviders=_binproviders_to_str(request.binproviders),
            overrides=_persisted_overrides_for_request(request),
            status=Binary.StatusChoices.QUEUED,
        )

    def _process_cmd(self, request: BinaryRequestEvent) -> list[str]:
        cmd = [
            "abxpkg",
            "install",
            f"--name={request.name}",
            f"--binproviders={_binproviders_to_str(request.binproviders)}",
        ]
        if request.overrides:
            cmd.append(f"--overrides={json.dumps(request.overrides, sort_keys=True)}")
        return cmd

    def _binary_event_json(self, event: BinaryEvent, binary) -> dict[str, Any]:
        if binary is not None:
            data = binary.to_json()
        else:
            data = {"type": "Binary", "name": event.name}
        data.update(
            {
                "type": "Binary",
                "name": event.name,
                "binproviders": event.binproviders,
                "binprovider": event.binprovider,
                "abspath": event.abspath,
                "version": str(event.version or ""),
                "sha256": event.sha256 or "",
                "status": "installed",
            },
        )
        return data

    async def _finalize_missing_process(self, request: BinaryRequestEvent, *, error: str = "") -> None:
        from archivebox.machine.models import Process
        from django_machine_process.models import canonical_binary_name

        if self.crawl and request.event_id not in self.process_ids_by_request_id:
            await self.on_BinaryRequestEvent__project_process(request)
        process_id = self.process_ids_by_request_id.pop(request.event_id, "")
        if not process_id:
            return
        process = await Process.objects.filter(id=process_id).afirst()
        if process is None or process.status == Process.StatusChoices.EXITED:
            return
        if not error and request.auto_install and not request.dry_run:
            # abxpkg leaves an unavailable explicit path unresolved instead of
            # installing a replacement by basename. Record the failure even
            # when the request handler completed without an exception.
            failure = BinaryInstallError(
                canonical_binary_name(request.name),
                _binproviders_to_str(request.binproviders),
                {"request": f"Binary request did not resolve: {request.name}"},
            )
            self.install_error = self.install_error or failure
            error = str(failure)
        process.ended_at = timezone.now()
        process.stderr = error or f"Binary request did not resolve: {request.name}"
        process.exit_code = 1
        process.status = Process.StatusChoices.EXITED
        await process.asave(update_fields=["ended_at", "stderr", "exit_code", "status", "modified_at"])

    async def on_BinaryRequestEvent__schedule_missing_finalize(self, request: BinaryRequestEvent) -> None:
        self.finalize_if_missing(
            request,
            BinaryEvent,
            self._finalize_missing_process,
            name=request.name,
            where=lambda candidate: bool(candidate.abspath),
        )

    def _process_output_dir(self, binary, request: BinaryRequestEvent) -> Path:
        raw_output_dir = str(request.extra_context.get("output_dir") or "").strip()
        if raw_output_dir:
            output_dir = Path(raw_output_dir).expanduser()
            if output_dir.name == str(binary.id):
                return output_dir.parent
            return output_dir
        return binary.output_dir.parent

    def _write_binary_index(self, binary, process, output_dir: Path) -> None:
        output_dir.mkdir(parents=True, exist_ok=True)
        index_path = output_dir / "index.jsonl"
        with index_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(binary.to_json()) + "\n")
            f.write(json.dumps(process.to_json()) + "\n")


def project_abxpkg_derived_cache_to_db(lib_dir: Path | str | None) -> None:
    """Mirror abxpkg subprocess-resolved binaries into ArchiveBox's DB.

    Hook shebangs resolve binaries through the abxpkg CLI in subprocesses, so
    those resolutions cannot emit in-process BinaryRequestEvent/BinaryEvent
    objects on the ArchiveBox runner bus. abxpkg's generic cross-process
    projection point is ``LIB_DIR/env/derived.env``; ArchiveBox imports those
    resolved records here after hook execution.
    """

    if lib_dir is None:
        return

    lib_path = Path(lib_dir).expanduser()
    derived_env_paths = sorted(lib_path.rglob("derived.env")) if lib_path.is_dir() else []
    if not derived_env_paths:
        return

    from archivebox.machine.models import Binary, Machine, Process
    from django_machine_process.models import canonical_binary_name

    machine = Machine.current()
    projections: dict[tuple[str, str, str, str], tuple[str, str]] = {}
    for derived_env_path in derived_env_paths:
        for record in load_derived_cache(derived_env_path).values():
            if not isinstance(record, Mapping):
                continue
            binary_name = canonical_binary_name(str(record.get("bin_name") or ""))
            abspath = str(record.get("abspath") or "").strip()
            if not binary_name or not abspath:
                continue
            binary_path = Path(resolve_env_projection(abspath))
            if not binary_path.exists():
                continue
            provider_name = str(record.get("provider_name") or "")
            resolved_provider_name = str(record.get("resolved_provider_name") or provider_name)
            identity = (
                binary_name,
                str(binary_path),
                str(record.get("loaded_version") or ""),
                str(record.get("loaded_sha256") or ""),
            )
            # Several provider cache files can describe the same installation.
            # Preserve the prior last-record-wins order without projecting every
            # duplicate as another database write and webhook event.
            previous_providers = projections.get(identity, ("", ""))
            projections[identity] = (
                provider_name or resolved_provider_name or previous_providers[0],
                resolved_provider_name or provider_name or previous_providers[1],
            )

    existing = {}
    duplicate_identities = set()
    for identities in batched(projections, 100):
        condition = Q()
        for name, abspath, version, sha256 in identities:
            condition |= Q(name=name, version=version, sha256=sha256)
        for binary in Binary.objects.filter(condition, machine=machine):
            if not binary.abspath:
                continue
            identity = (binary.name, resolve_env_projection(binary.abspath), binary.version, binary.sha256)
            if identity not in projections:
                continue
            if identity in existing and existing[identity].pk != binary.pk:
                duplicate_identities.add(identity)
            existing[identity] = binary

    for identity, (provider_name, resolved_provider_name) in projections.items():
        binary_name, installed_abspath, version, sha256 = identity
        binary = existing.get(identity)
        if binary is None:
            # Keep get_or_create for a genuinely new installation: another CLI
            # may have registered it since the bounded read above completed.
            binary, _created = Binary.objects.get_or_create(
                machine=machine,
                name=binary_name,
                abspath=installed_abspath,
                version=version,
                sha256=sha256,
                defaults={
                    "status": Binary.StatusChoices.QUEUED,
                    "binproviders": provider_name or resolved_provider_name or "env",
                },
            )
        updates = {
            "abspath": installed_abspath,
            "binproviders": provider_name or resolved_provider_name or binary.binproviders or "env",
            "binprovider": resolved_provider_name or provider_name or binary.binprovider,
            "status": Binary.StatusChoices.INSTALLED,
            "retry_at": None,
        }
        # Reconcile legacy aliases even if this particular row is unchanged.
        # Warm projections still perform only the bounded read above.
        coalesce = identity in duplicate_identities or binary.abspath != installed_abspath
        if not coalesce and all(getattr(binary, key) == value for key, value in updates.items()):
            continue
        previous_projection = (binary.status, binary.binprovider)
        for key, value in updates.items():
            setattr(binary, key, value)
        if coalesce:
            ArchiveBoxBinaryService._save_resolved_binary(binary)
        else:
            binary.save(update_fields=[*updates, "modified_at"])
        if (binary.status, binary.binprovider) == previous_projection:
            continue

        output_dir = binary.output_dir.parent
        output_dir.mkdir(parents=True, exist_ok=True)
        now = timezone.now()
        process = Process.objects.create(
            machine=machine,
            iface=None,
            process_type=Process.TypeChoices.BINARY,
            worker_type="",
            pwd=str(output_dir),
            cmd=[
                "abxpkg",
                "run",
                "--script",
                f"--name={binary_name}",
                f"--binproviders={binary.binproviders}",
            ],
            env={},
            timeout=0,
            pid=None,
            url=None,
            started_at=now,
            ended_at=now,
            stdout=json.dumps(
                {
                    "type": "Binary",
                    "name": binary_name,
                    "binproviders": binary.binproviders,
                    "binprovider": binary.binprovider,
                    "abspath": binary.abspath,
                    "version": binary.version,
                    "sha256": binary.sha256,
                    "status": "installed",
                },
            )
            + "\n",
            stderr="",
            exit_code=0,
            status=Process.StatusChoices.EXITED,
            retry_at=None,
            binary=binary,
        )
        index_path = output_dir / "index.jsonl"
        with index_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(binary.to_json()) + "\n")
            f.write(json.dumps(process.to_json()) + "\n")


def _provider_names(binproviders: str | list[str] | None) -> list[str]:
    if isinstance(binproviders, str):
        raw_names = [part.strip() for part in binproviders.split(",")]
    elif binproviders:
        raw_names = [str(part).strip() for part in binproviders]
    else:
        raw_names = ["env"]
    names: list[str] = []
    for name in raw_names:
        if name and name not in names:
            names.append(name)
    return names or ["env"]


def _binproviders_to_str(binproviders: str | list[str] | None) -> str:
    return ",".join(_provider_names(binproviders))


def _persisted_overrides_for_request(request: BinaryRequestEvent | None) -> dict[str, Any]:
    if request is None:
        return {}
    return dict(request.overrides or {})


async def binary_config() -> tuple[dict[str, Any], dict[str, Any]]:
    from archivebox.config.common import RUNTIME_REPORTING_CONFIG_KEYS, get_config, normalize_runtime_config
    from archivebox.machine.models import Machine

    config = get_config(include_machine=False)
    machine = await sync_to_async(Machine.current, thread_sensitive=True)()
    derived_config = normalize_runtime_config(
        machine.config,
        exclude_keys=RUNTIME_REPORTING_CONFIG_KEYS | {"SECRET_KEY", "_SECRET_KEY_DB", "_COLLECTION_ID"},
    )
    config = config.for_crawl()
    config = normalize_runtime_config(config)
    return config, derived_config


async def _run_binary(binary_id: str) -> None:
    from archivebox.services import bus_name, create_bus, register_services
    from archivebox.config.common import filter_crawl_env
    from archivebox.plugins.discovery import get_plugin_catalog
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.orchestrator import publish_config_events
    from abx_dl.services.binary_service import PluginBinaryEnvService

    from archivebox.machine.models import Binary

    binary = await Binary.objects.aget(id=binary_id)
    config, derived_config = await binary_config()
    bus = create_bus(
        name=bus_name("ArchiveBox_binary", str(binary.id)),
        total_timeout=1800.0,
        config=config,
    )
    _, binary_process_service, _ = register_services(bus, lib_dir=Path(config["ABXPKG_LIB_DIR"]))
    catalog = get_plugin_catalog()
    config["ABX_RUNTIME"] = "archivebox"
    PluginBinaryEnvService(bus, catalog=catalog)
    HookProcessService(bus, emit_jsonl=False, interactive_tty=False, env_filter=filter_crawl_env)
    await publish_config_events(bus, config, derived_config)

    request = bus.emit(
        BinaryRequestEvent(
            name=binary.name,
            binproviders=binary.binproviders,
            overrides=binary.overrides or None,
            extra_context={
                "plugin_name": "archivebox",
                "hook_name": "archivebox_binary_run",
                "output_dir": str(binary.output_dir),
                "binary_id": str(binary.id),
                "machine_id": str(binary.machine_id),
            },
        ),
    )
    try:
        await request.now(first_result=True)
    finally:
        await bus.wait_until_idle()
        await binary_process_service.flush_missing_finalizers()
    resolved = await bus.find(BinaryEvent, child_of=request, past=True, future=False, name=binary.name)
    if isinstance(resolved, BinaryEvent):
        # Resolution can succeed while a DB projection handler fails. Surface
        # that failure instead of returning success with a queued Binary.
        await resolved.event_results_list()


def run_binary(binary_id: str) -> None:
    asyncio.run(_run_binary(binary_id))


async def _run_install(plugin_names: list[str] | None = None) -> None:
    from abx_dl.models import Snapshot as AbxSnapshot
    from archivebox.services import count_selected_hooks, create_bus, progress_console, register_services
    from archivebox.config.common import filter_crawl_env
    from archivebox.plugins.discovery import get_plugin_catalog
    from abx_dl.services.process_service import ProcessService as HookProcessService
    from abx_dl.orchestrator import publish_config_events, run_install_event
    from abx_dl.cli import LiveBusUI
    from abx_dl.services import PluginBinariesService
    from abx_dl.services.binary_service import PluginBinaryEnvService
    from abx_dl.orchestrator import compute_install_phase_timeout, get_install_plugins

    from archivebox.plugins.discovery import get_enabled_plugins, prepare_installed_static_assets
    from archivebox.search.backends import get_available_backends

    catalog = get_plugin_catalog()
    config, derived_config = await binary_config()
    bus = create_bus(name="ArchiveBox_install", total_timeout=3600.0, config=config)
    _, binary_process_service, _ = register_services(bus)
    live_stream = None
    bus_destroyed = False

    try:
        if plugin_names:
            selected_plugins = catalog.select(plugin_names)
        else:
            # Follow the same scan eligibility as search and "archivebox version".
            # An explicit install request can still provision a fallback scanner.
            available = {plugin.name for plugin in get_available_backends(config).values()}
            selected_plugins = catalog.select(
                get_enabled_plugins(config=config),
                disabled_names=[name for name, plugin in catalog.items() if plugin.config.search_scan and name not in available],
            )
        if not selected_plugins:
            return
        plugins_label = ", ".join(plugin_names) if plugin_names else f"enabled ({len(selected_plugins)} of {len(catalog)} available)"
        install_config = dict(config)
        for plugin in selected_plugins.values():
            if plugin.enabled_key in plugin.config.properties:
                install_config[plugin.enabled_key] = True
        install_config["ABX_RUNTIME"] = "archivebox"
        install_timeout = compute_install_phase_timeout(get_install_plugins(selected_plugins), install_config)
        timeout_seconds = config["TIMEOUT"]
        stdout_is_tty = sys.stdout.isatty()
        stderr_is_tty = sys.stderr.isatty()
        interactive_tty = stdout_is_tty or stderr_is_tty
        ui_console = None
        live_ui = None

        if interactive_tty:
            stream = sys.stderr if stderr_is_tty else sys.stdout
            if os.path.exists("/dev/tty"):
                try:
                    live_stream = open("/dev/tty", "w", buffering=1, encoding=stream.encoding or "utf-8")
                    stream = live_stream
                except OSError:
                    live_stream = None
            ui_console = progress_console(stream, interactive_tty)

        with TemporaryDirectory(prefix="archivebox-install-") as temp_dir:
            output_dir = Path(temp_dir)
            if ui_console is not None:
                live_ui = LiveBusUI(
                    bus,
                    total_hooks=count_selected_hooks(selected_plugins, None),
                    timeout_seconds=timeout_seconds,
                    ui_console=ui_console,
                    interactive_tty=interactive_tty,
                )
                live_ui.print_intro(
                    url="install",
                    output_dir=output_dir,
                    plugins_label=plugins_label,
                )
            with live_ui if live_ui is not None else nullcontext():
                try:
                    HookProcessService(bus, emit_jsonl=False, interactive_tty=interactive_tty, env_filter=filter_crawl_env)
                    PluginBinaryEnvService(bus, catalog=selected_plugins)
                    install_snapshot = AbxSnapshot(url="")
                    PluginBinariesService(
                        bus,
                        catalog=selected_plugins,
                        auto_install=True,
                        install_plugins=get_install_plugins(selected_plugins),
                        output_dir=output_dir,
                        snapshot=install_snapshot,
                    )
                    await publish_config_events(bus, install_config, derived_config)
                    await run_install_event(bus, install_snapshot, output_dir, install_timeout)
                finally:
                    try:
                        await bus.wait_until_idle()
                        await binary_process_service.flush_missing_finalizers()
                    finally:
                        await bus.destroy(clear=False)
                        bus_destroyed = True
                # Explicit installs require every requested binary. Capture
                # shares the finalizers but must still run healthy plugins.
                if binary_process_service.install_error is not None:
                    raise binary_process_service.install_error
                await asyncio.to_thread(prepare_installed_static_assets, selected_plugins, install_config)
    finally:
        if not bus_destroyed:
            await bus.destroy(clear=False)
        try:
            if live_stream is not None:
                live_stream.close()
        except Exception:
            pass


def run_install(*, plugin_names: list[str] | None = None) -> None:
    asyncio.run(_run_install(plugin_names=plugin_names))
