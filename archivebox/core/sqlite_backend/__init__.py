_use_default_page_cache = False


def use_sqlite_default_page_cache() -> None:
    global _use_default_page_cache
    _use_default_page_cache = True


def sqlite_page_cache_init_command() -> str:
    # Keep ArchiveBox's existing default for the CLI and capture processes.
    # Web workers share kernel file-cache pages instead of growing the same
    # private SQLite page cache independently for every connection.
    return "" if _use_default_page_cache else "PRAGMA cache_size = -131072;"


def sqlite_memory_headroom():
    # SQLite needs real memory beyond the worker reserve. Swap cannot hold hot pages.
    from django.conf import settings
    from archivebox.workers.resource_admission import resource_admission

    return resource_admission.memory_headroom(minimum_free=settings.CONFIG.MEMORY_MIN_FREE, include_swap=False, respect_high=True)
