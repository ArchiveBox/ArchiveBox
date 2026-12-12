_use_default_page_cache = False


def use_sqlite_default_page_cache() -> None:
    global _use_default_page_cache
    _use_default_page_cache = True


def sqlite_page_cache_init_command() -> str:
    # Keep ArchiveBox's existing default for the CLI and capture processes.
    # Web workers share kernel file-cache pages instead of growing the same
    # private SQLite page cache independently for every connection.
    return "" if _use_default_page_cache else "PRAGMA cache_size = -131072;"
