from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django_abxbus import db_context

from .models import Persona

if TYPE_CHECKING:
    from archivebox.config.common import ArchiveBoxBaseConfig
    from archivebox.crawls.base_algorithm import StartProfile
    from archivebox.crawls.models import Crawl


class PersonaRuntime:
    """Own the staged profile and cookie updates for a single crawl."""

    def __init__(self, crawl: Crawl, refresh_browser: Callable[[Path], Awaitable[None]]):
        self.crawl = crawl
        self.refresh_browser = refresh_browser
        self.persona: Persona | None = None
        self.runtime_persona: Persona | None = None
        self.cookie_version: str | None = None
        self._copy: Future[None] | None = None

    def resolve(self) -> None:
        self.persona = self.crawl.resolve_persona()
        self.runtime_persona = self.persona or Persona(name="Default")
        self.cookie_version = (self.runtime_persona.config or {}).get("BROWSER_EXTENSION_COOKIES_HASH")

    def prepare(self, config: ArchiveBoxBaseConfig, env: dict[str, Any], start_profile: StartProfile | None) -> None:
        assert self.runtime_persona is not None
        runtime = self.runtime_persona.prepare_runtime_for_crawl(
            self.crawl,
            chrome_binary=config["CHROME_BINARY"],
            use_template=self.persona is not None,
            start_profile=start_profile,
        )
        # Persona staging happens after get_config. Do not restore saved
        # credentials over an explicit path (or an empty opt-out).
        # The Persona template directory and the staged Chrome profile
        # have different lifetimes. Only the staged paths belong to hooks.
        settings_keys = env.keys() - type(config).runtime_derived_config_keys()
        config.update({key: value for key, value in runtime.items() if key not in settings_keys})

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

    async def wait_for_profile(self) -> None:
        if self._copy is not None:
            # Setup may never have started if ownership changed.
            # Never remove the runtime underneath the copy process.
            await asyncio.wait([asyncio.wrap_future(self._copy)])

    async def release(self) -> None:
        if self.runtime_persona:
            async with db_context():
                await sync_to_async(self.runtime_persona.cleanup_runtime_for_crawl)(self.crawl)
