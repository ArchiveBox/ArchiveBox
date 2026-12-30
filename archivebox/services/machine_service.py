from __future__ import annotations

from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async

from abx_dl.events import MachineEvent
from abx_dl.services.base import BaseService

if TYPE_CHECKING:
    from abxbus.event_bus import EventBus
    from archivebox.config.common import ArchiveBoxBaseConfig
    from archivebox.machine.models import Machine, NetworkInterface, Process


def _is_binary_event_key(key: str) -> bool:
    """``MachineEvent`` projector only ever writes binary-related state.

    ``Machine.config`` mirrors ``ArchiveBox.conf`` so arbitrary user keys can
    legitimately live there — but they get there through the file ↔ DB sync,
    not through events. Letting events write arbitrary keys would let an
    untrusted plugin overwrite security-sensitive user config (the file ↔ DB
    mirror is a security boundary), so the projector strips anything that
    isn't a binary path or the binary install cache.
    """
    if key.startswith("ABX_") and key.endswith("CACHE"):
        return True
    return key.endswith("_BINARY")


def _strip_to_binary_keys(config: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    return {key: value for key, value in config.items() if _is_binary_event_key(str(key))}


class MachineService(BaseService):
    LISTENS_TO = [MachineEvent]
    EMITS = []

    def __init__(self, bus: EventBus) -> None:
        super().__init__(bus)
        self.bus.on(MachineEvent, self.on_MachineEvent__save_to_db)

    async def on_MachineEvent__save_to_db(self, event: MachineEvent) -> None:
        from archivebox.machine.models import Machine

        if event.config_type != "derived":
            return

        machine = await sync_to_async(Machine.current, thread_sensitive=True)()
        # Machine.current caches process identity, but the admin/CLI can commit
        # new settings while this runner stays alive. Binary events are patches:
        # merging into startup config would erase those edits (including BASE_URL
        # just saved by first-run setup) and mirror the stale values to disk.
        await machine.arefresh_from_db(fields=["config"])
        old_config = dict(machine.config or {})
        config = dict(old_config)

        if event.config is not None:
            binary_only = _strip_to_binary_keys(event.config)
            config.update(binary_only)
        elif event.method == "update":
            key = event.key.replace("config/", "", 1).strip()
            if key and _is_binary_event_key(key):
                config[key] = event.value
        elif event.method == "unset":
            key = event.key.replace("config/", "", 1).strip()
            if key and _is_binary_event_key(key):
                config.pop(key, None)
        else:
            return

        if config == old_config:
            return
        machine.config = config
        await machine.asave(update_fields=["config", "modified_at"])

    def prepare(self) -> tuple[Machine, NetworkInterface, Process]:
        from archivebox.machine.models import Machine, NetworkInterface, Process

        # Validate saved binary paths at the execution boundary, including
        # config edited since this process first registered its Machine.
        machine = Machine._sanitize_config(Machine.current())
        current_iface = NetworkInterface.current(refresh=True)
        current_process = Process.current()
        if current_process.iface_id != current_iface.id or current_process.machine_id != current_iface.machine_id:
            current_process.iface = current_iface
            current_process.machine = current_iface.machine
            current_process.save(update_fields=["iface", "machine", "modified_at"])
        return machine, current_iface, current_process

    def derived_config(self, machine: Machine, config: ArchiveBoxBaseConfig, env: dict[str, Any]) -> dict[str, Any]:
        from archivebox.config.common import RUNTIME_REPORTING_CONFIG_KEYS, _is_cookie_file_config_key

        # The collection ID identifies this database across server addresses.
        # It is not a machine setting for a hook to inherit or report back.
        return {
            key: value
            for key, value in (machine.config or {}).items()
            if key not in env
            and key not in RUNTIME_REPORTING_CONFIG_KEYS | {"SECRET_KEY", "_SECRET_KEY_DB", "_COLLECTION_ID"}
            and not _is_cookie_file_config_key(key)
            and (not key.endswith("_BINARY") or value == config.get(key))
        }

    def start_services(self, current_process: Process, config: ArchiveBoxBaseConfig, selected_plugins: list[str] | None) -> None:
        import os
        from archivebox.machine.models import Process

        # Standalone `run` has no supervisor starting services alongside
        # it. Wait for the selected plugins' services before firing hooks.
        if current_process.process_type == Process.TypeChoices.ORCHESTRATOR and not os.environ.get("SUPERVISOR_PROCESS_NAME"):
            from archivebox.plugins.services import ensure_plugin_services

            ensure_plugin_services(
                config,
                context="runner",
                plugin_names=selected_plugins,
                reason="crawl",
            )
