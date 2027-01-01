from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django_abxbus import db_context
from django_abx_model_workers.events import TaskSetReleaseEvent, TaskSetCleanupEvent
from django_abx_model_workers.claims import claim_lost

from .models import Persona

if TYPE_CHECKING:
    from abxbus import EventBus
    from abx_dl.catalog import PluginCatalog
    from archivebox.config.common import ArchiveBoxBaseConfig
    from archivebox.crawls.base_algorithm import StartProfile
    from archivebox.crawls.models import Crawl


def browser_profile_plugin() -> str:
    from archivebox.plugins.discovery import get_plugin_catalog

    return get_plugin_catalog().find_command("browser-profile").plugin_name


def browser_isolation(config: ArchiveBoxBaseConfig) -> str:
    from archivebox.plugins.discovery import get_plugin_app

    provider = get_plugin_app(browser_profile_plugin())
    assert provider is not None
    return provider.get_browser_isolation(config)


def uses_shared_browser(config: ArchiveBoxBaseConfig) -> bool:
    from archivebox.plugins.discovery import get_enabled_plugins

    # Include required dependencies even when the selector only names
    # a page extractor, otherwise two runners could share one profile.
    return browser_profile_plugin() in get_enabled_plugins(config=config) and browser_isolation(config) == "crawl"


class PersonaRuntime:
    """Own the staged profile and cookie updates for a single crawl."""

    def __init__(self, crawl: Crawl, bus: EventBus, catalog: PluginCatalog):
        self.crawl = crawl
        self.bus = bus
        self.catalog = catalog
        self.persona: Persona | None = None
        self.runtime_persona: Persona | None = None
        self.config: ArchiveBoxBaseConfig
        self.cookie_version: str | None = None
        self._copy: Future[None] | None = None
        self.bus.on(TaskSetCleanupEvent, self.on_TaskSetCleanupEvent)
        self.bus.on(TaskSetReleaseEvent, self.on_TaskSetReleaseEvent)

    def resolve(self) -> None:
        self.persona = self.crawl.resolve_persona()
        self.runtime_persona = self.persona or Persona(name="Default")
        self.cookie_version = (self.runtime_persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")

    def prepare(self, config: ArchiveBoxBaseConfig, env: dict[str, Any], start_profile: StartProfile | None) -> None:
        assert self.runtime_persona is not None
        from archivebox.plugins.discovery import get_plugin_special_config

        self.config = config
        runtime = self.runtime_persona.prepare_runtime_for_crawl(
            self.crawl,
            browser_binary=get_plugin_special_config(browser_profile_plugin(), config)["binary"],
            use_template=self.persona is not None,
            start_profile=start_profile,
        )
        # Persona staging happens after get_config. Do not restore saved
        # credentials over an explicit path (or an empty opt-out).
        # The Persona template directory and the staged browser profile
        # have different lifetimes. Only the staged paths belong to hooks.
        settings_keys = env.keys() - type(config).runtime_derived_config_keys()
        config.update({key: value for key, value in runtime.items() if key not in settings_keys})

    async def refresh_browser(self, root: Path) -> None:
        from abx_dl.config import get_plugin_env
        from abx_dl.services.binary_service import build_plugin_process_env

        from archivebox.plugins.discovery import get_plugin_app

        plugin = self.catalog[browser_profile_plugin()]
        provider = get_plugin_app(plugin.name)
        assert provider is not None
        directory = Path(self.crawl.output_dir)
        runtime = await get_plugin_env(self.bus, plugin=plugin, run_output_dir=directory)
        env = await build_plugin_process_env(self.bus, catalog=self.catalog, plugin=plugin, runtime_env=runtime.to_env())

        def refresh():
            # The newest config on the bus can belong to a different
            # snapshot. The crawl owns the shared browser and its opt-outs.
            assert self.persona is not None
            config = self.config.for_crawl_runtime(
                crawl=self.crawl,
                persona=self.persona,
                runtime_overrides=self.persona.runtime_config(root),
            )
            provider.refresh_cookies(directory, root, env, runtime.TIMEOUT, config)

        await asyncio.to_thread(refresh)

    async def refresh_cookies(self, persona: Persona, root: Path, shared_browser: bool) -> None:
        from archivebox.storage.inputs import refresh_cookies

        version = (persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")
        if persona != self.persona or not version or version == self.cookie_version:
            return
        await asyncio.to_thread(refresh_cookies, persona, root)
        # Isolated profiles load the updated files on their next launch.
        if shared_browser:
            await self.refresh_browser(root)
        self.cookie_version = version

    def start_profile(self, loop: asyncio.AbstractEventLoop, copy: Callable[[ExitStack], None], lock: ExitStack) -> None:
        # Django prepares the profile on its database thread. Keep the copy
        # on the runner's loop so cancellation and cleanup wait on the same work.
        self._copy = asyncio.run_coroutine_threadsafe(asyncio.to_thread(copy, lock), loop)

    async def ready(self) -> None:
        if self._copy is not None:
            await asyncio.shield(asyncio.wrap_future(self._copy))

    async def on_TaskSetCleanupEvent(self, event: TaskSetCleanupEvent) -> None:
        if self._copy is not None:
            # Setup may never have started if ownership changed.
            # Never remove the runtime underneath the copy process.
            await asyncio.wait([asyncio.wrap_future(self._copy)])

    async def on_TaskSetReleaseEvent(self, event: TaskSetReleaseEvent) -> None:
        if not claim_lost() and self.runtime_persona:
            async with db_context():
                await sync_to_async(self.runtime_persona.cleanup_runtime_for_crawl)(self.crawl)
