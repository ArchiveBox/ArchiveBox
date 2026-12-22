"""Best-effort reuse of unchanged admin list pages between HTTP workers."""

from hashlib import sha256
from os import stat

from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.utils.timezone import get_current_timezone_name
from django.utils.translation import get_language

from archivebox.core.context_processors import get_static_cache_key


def _stamp(path):
    info = stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def snapshot_list_key(request, using, *scope, query=None, plugin=None):
    # Only the stock, read-only admin list can reuse rendered cells. Keep
    # public visibility, delegated permissions and search streams entirely live.
    db = connections[using]
    if (
        request.method != "GET"
        or request.resolver_match.url_name != "core_snapshot_changelist"
        or not request.user.is_superuser
        or settings.DEBUG
        or settings.CUSTOM_TEMPLATES_ENABLED
        or not (db.vendor == "sqlite" or (plugin and db.vendor == "postgresql"))
        or db.in_atomic_block
        or not db.get_autocommit()
        or (request.GET.get("q") and not plugin)
        or "_embedded" in request.GET
    ):
        return None
    try:
        # data_version is connection-local. Independent workers can instead
        # notice writes to either the SQLite database or its WAL, including
        # bulk updates that don't touch Snapshot.modified_at. Never stat captures.
        path = str(db.settings_dict["NAME"])
        if not path or path == ":memory:" or path.startswith("file:"):
            return None
        if db.vendor == "postgresql":
            # A collection can have multiple writers and unrelated session,
            # worker and logging traffic. Only changes to the source tables
            # invalidate these short-lived display fragments. Statistics can
            # lag a commit, so callers must still check live snapshot scope.
            with db.cursor() as cursor:
                cursor.execute("""
                    SELECT current_database(), current_schema(), pg_postmaster_start_time(),
                           relid, pg_stat_get_tuples_inserted(relid),
                           pg_stat_get_tuples_updated(relid), pg_stat_get_tuples_deleted(relid)
                    FROM unnest(ARRAY['core_snapshot', 'core_archiveresult', 'core_snapshot_tags',
                                      'core_tag', 'crawls_crawl', 'auth_user']::regclass[]) AS tables(relid)
                    WHERE current_setting('track_counts') = 'on'
                """)
                database = cursor.fetchall()
            if not database:
                return None
            wal = None
        else:
            database = _stamp(path)
            try:
                wal = _stamp(path + "-wal")
            except FileNotFoundError:
                wal = None
        # Relative dates and limited smart folders can change membership
        # without changing the URL. Include the actual ordered SQL and bindings.
        if query is not None:
            scope = (*scope, query.get_compiler(using=using).as_sql())
        config = request.archivebox_config
        key = (
            plugin,
            path,
            database,
            wal,
            get_static_cache_key(),
            request.user.pk,
            request.build_absolute_uri(request.path),
            config.BASE_URL,
            config.SERVER_SECURITY_MODE,
            get_current_timezone_name(),
            get_language(),
            scope,
        )
        return "snapshot-list:" + sha256(repr(key).encode()).hexdigest()
    except (OSError, EmptyResultSet):
        return None


def read_snapshot_list(key):
    if key:
        try:
            return caches["search_results"].get(key)
        except Exception:
            # An unavailable scratch volume or an unreadable entry is a miss.
            pass
    return None


def save_snapshot_list(key, value, *, timeout=60):
    if key:
        try:
            caches["search_results"].set(key, value, timeout=timeout)
        except Exception:
            # A full or read-only cache must never interrupt a streamed page.
            pass
