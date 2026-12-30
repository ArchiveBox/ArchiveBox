__package__ = "archivebox.search"

from functools import cache
from typing import Any

import django_search_backends

from archivebox.config.common import ArchiveBoxBaseConfig, get_config


def iter_backend_content_ids(command, query, *, environ, timeout, stop_event=None, paginate_words=False, progress=None):
    """Read raw full-text hits through the provider's streaming interface."""
    from archivebox.plugins.discovery import get_plugin_app

    ids = django_search_backends.iter_backend_content_ids(
        get_plugin_app(command.plugin_name),
        query,
        environ=environ,
        timeout=timeout,
        stop_event=stop_event,
        paginate_words=paginate_words,
        progress=progress,
        backend_name=command.plugin_name,
    )
    if ids is not None:
        return ids

    from abx_dl.execution import iter_plugin_command
    from archivebox.config.constants import CONSTANTS

    return iter_plugin_command(
        command,
        arguments={"query": query, "search_mode": "contents"},
        env=environ,
        cwd=CONSTANTS.DATA_DIR,
        timeout=timeout,
        stop_event=stop_event,
    )


@cache
def _search_backends():
    # Discovery is shared across requests. Scan eligibility depends on the
    # collection's configuration and must be checked on each lookup.
    from archivebox.plugins.discovery import get_search_backends

    return get_search_backends()


def get_available_backends(config=None) -> dict:
    return django_search_backends.get_available_backends(_search_backends(), config or get_config())


def get_backend(config: ArchiveBoxBaseConfig | dict[str, Any] | None = None, **config_kwargs: Any) -> Any:
    return django_search_backends.get_backend(_search_backends(), config or get_config(**config_kwargs))
