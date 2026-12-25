from __future__ import annotations

from typing import cast
import atexit
import json
import os
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from json import decoder
import re

from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.backends.sqlite3.schema import DatabaseSchemaEditor as DjangoSQLiteSchemaEditor
from django.db.backends.sqlite3.base import DatabaseWrapper as DjangoSQLiteDatabaseWrapper
from django.db.backends.sqlite3.base import SQLiteCursorWrapper as DjangoSQLiteCursorWrapper


def _search_regex(text, pattern, ignore_case):
    # SQLite progress handlers cannot interrupt Python's re.search inside
    # a single SQL function. Bound each match, including in immediate rules.
    import regex

    if text is None:
        return None
    return regex.search(pattern, text, regex.I if ignore_case else 0, timeout=0.1) is not None


def _has_saved_output(manifest):
    """Match the icon EXISTS query without parsing unneeded manifest entries.

    JSONField's database constraint already validates the complete JSON. Decode
    keys and skip only excluded values; an opening brace establishes object
    metadata for the first real file without decoding the rest of the document.
    """
    if manifest == "{}":
        return None  # Legacy results may instead have only an output_str path.
    if not manifest:
        return False
    index = 0
    while manifest[index] in " \t\r\n":
        index += 1
    if manifest[index] != "{":
        value = json.loads(manifest)
        return isinstance(value, list) and any(isinstance(item, dict) for item in value)
    index += 1
    decode = None
    while True:
        while manifest[index] in " \t\r\n,":
            index += 1
        if manifest[index] == "}":
            return False
        # A key is always a string, so read it directly. Only excluded entries
        # need a general JSON decoder to skip their values.
        key, index = getattr(decoder, "scanstring")(manifest, index + 1)
        while manifest[index] in " \t\r\n:":
            index += 1
        if manifest[index] == "{" and not key.lower().endswith((".pid", ".log", ".sh")):
            return True
        if decode is None:
            decode = json.JSONDecoder().raw_decode
        _value, index = decode(manifest, index)


def _saved_output_prefix(connection, rowid):
    # A responses manifest can occupy thousands of overflow pages. Read one
    # bounded prefix in the same SQLite read transaction as the outer query.
    # The JSON constraint guarantees a complete document, so a decisive first
    # key is sufficient even when its metadata extends beyond this prefix.
    try:
        with connection.blobopen("core_archiveresult", "output_files", rowid, readonly=True) as source:
            return _has_saved_output(source.read(1024).decode("utf-8"))
    except (IndexError, ValueError, sqlite3.Error):
        # A split key, UTF-8 character or long excluded entry is inconclusive.
        # NULL asks SQLite to evaluate the full predicate for that row.
        return None


def _sqlite_lock_retry_timeout() -> float:
    from django.conf import settings

    return settings.CONFIG.SQLITE_LOCK_RETRY_TIMEOUT


def _sqlite_lock_retry_interval() -> float:
    from django.conf import settings

    return settings.CONFIG.SQLITE_LOCK_RETRY_INTERVAL


def _format_sql(query: str, params=None) -> str:
    compact = " ".join(str(query).split())
    match = re.match(r'^(INSERT INTO|UPDATE|DELETE FROM|SELECT) "?([A-Za-z0-9_]+)"?', compact, flags=re.IGNORECASE)
    if match:
        compact = f"{match.group(1).upper()} {match.group(2)}"
    if params is not None:
        if isinstance(params, str):
            params_summary = params
        elif isinstance(params, (tuple, list)):
            preview = ", ".join(repr(param)[:60] for param in params[:4])
            params_summary = f"{len(params)} params: {preview}"
        elif isinstance(params, Mapping):
            preview = ", ".join(f"{key}={repr(value)[:60]}" for key, value in list(params.items())[:4])
            params_summary = f"{len(params)} params: {preview}"
        else:
            params_summary = repr(params)[:120]
        compact = f"{compact} ({params_summary})"
    return compact[:260]


def _log_locked_database(query: str, params=None, *, attempt: int, elapsed: float, retry_interval: float) -> None:
    from rich.console import Console

    from archivebox.misc.db import log_sqlite_lock_holders

    console = Console(stderr=True)
    console.print(
        f"[yellow][*] SQLite database is locked for {elapsed:.0f}s; retrying in {retry_interval:g}s... attempt={attempt}[/yellow]",
    )
    console.print(f"[yellow]    Query: {_format_sql(query, params)}[/yellow]")
    log_sqlite_lock_holders(console)


def _connection_in_transaction(connection) -> bool:
    try:
        return bool(connection and connection.in_transaction)
    except (AttributeError, sqlite3.Error):
        return False


def _is_inside_atomic(db_wrapper) -> bool:
    return bool(db_wrapper is not None and getattr(db_wrapper, "in_atomic_block", False))


def _abort_locked_database(query: str, params=None, *, elapsed: float, db_wrapper=None) -> None:
    raise sqlite3.OperationalError(
        f"SQLite database remained locked for {elapsed:.0f}s while running {_format_sql(query, params)}; "
        "aborting instead of retrying indefinitely",
    )


def _retry_locked_database(action, query: str, params=None, *, db_wrapper=None):
    attempt = 0
    started_at = time.monotonic()
    while True:
        try:
            return action()
        except Exception as err:
            from archivebox.misc.db import sqlite_lock_error

            if not sqlite_lock_error(err):
                raise
            # A caller-owned transaction must remain intact on failure. Django
            # clears in_atomic_block before COMMIT; SQLite's transaction flag
            # also covers explicit BEGIN and set_autocommit(False) callers.
            if _is_inside_atomic(db_wrapper) or _connection_in_transaction(getattr(db_wrapper, "connection", None)):
                raise
            attempt += 1
            elapsed = time.monotonic() - started_at
            retry_timeout = _sqlite_lock_retry_timeout()
            retry_interval = _sqlite_lock_retry_interval()
            _log_locked_database(query, params, attempt=attempt, elapsed=elapsed, retry_interval=retry_interval)
            if retry_timeout and elapsed >= retry_timeout:
                _abort_locked_database(query, params, elapsed=elapsed, db_wrapper=db_wrapper)
            time.sleep(retry_interval)


class SQLiteCursorWrapper(DjangoSQLiteCursorWrapper):
    def execute(self, query, params=None):
        if params is None:
            return _retry_locked_database(
                lambda: super(SQLiteCursorWrapper, self).execute(query),
                query,
                db_wrapper=getattr(self, "db_wrapper", None),
            )
        param_names = list(params) if isinstance(params, Mapping) else None
        converted_query = self.convert_query(query, param_names=param_names)
        return _retry_locked_database(
            lambda: super(DjangoSQLiteCursorWrapper, self).execute(converted_query, cast(dict[str, object] | Sequence[object], params)),
            converted_query,
            params,
            db_wrapper=getattr(self, "db_wrapper", None),
        )

    def executemany(self, query, param_list):
        # In autocommit, earlier rows may already be durable when a later row
        # fails. Replaying the batch can duplicate writes. Preserve Django's
        # error and transaction semantics, without materializing the iterator.
        return super().executemany(query, param_list)


# WHY: Django's ASGI handler runs each request's sync code in a brand-new
# thread (asgiref ThreadSensitiveContext), so thread-local connections never
# outlive one request. Opening one costs sqlite3.connect, ~40 function
# registrations and ~10 PRAGMAs: ~15-19% of the CPU of a snap-host file GET on
# the demo host. A cleanly closed autocommit connection is instead parked here
# for the next thread. Idle connections hold no locks, and they are checked out
# exclusively (Django already opens SQLite with check_same_thread=False).
_IDLE_CONNECTIONS: dict[tuple, list[tuple[tuple[int, int], sqlite3.Connection]]] = {}
_IDLE_CONNECTIONS_LOCK = threading.Lock()
# Retain a bounded number of handles after a burst. Their page caches avoid
# repeated reads and filesystem decompression; release idle pages under pressure.
# Active requests can still open independent connections.
_MAX_IDLE_CONNECTIONS = 8
# Only one handle per worker gets the larger list budget. SQLite owns the
# pages and invalidates them on writes. Never keep a database alive for it.
_list_connection_id: int | None = None
_LIST_HEADROOM = 1024**3


def prepare_list_query(db) -> None:
    """Retain frequently revisited result pages on one pooled HTTP connection."""
    global _list_connection_id
    from archivebox.core.sqlite_backend import sqlite_page_cache_init_command
    from archivebox.workers.resource_admission import resource_admission
    from django.conf import settings

    if sqlite_page_cache_init_command() or any("cache_size" in cmd.lower() for cmd in db.init_commands):
        return
    db.ensure_connection()
    conn = db.connection
    if db._idle_pool_key is None or _list_connection_id is not None:
        return
    # Reaching sizes and legacy paths after manifests can read 15–20 MiB
    # for one list. SQLite's stock 2 MiB evicts even the start of that list.
    # Leave ordinary requests, CLI connections and explicit budgets alone.
    try:
        spare = resource_admission.memory_headroom(minimum_free=settings.CONFIG.MEMORY_MIN_FREE, include_swap=False, respect_high=True)
        if spare < _LIST_HEADROOM or conn.execute("PRAGMA cache_size").fetchone() != (-2000,):
            return
        with _IDLE_CONNECTIONS_LOCK:
            if _list_connection_id is None:
                conn.execute("PRAGMA cache_size = -65536").close()
                _list_connection_id = id(conn)
    except (OSError, sqlite3.Error):
        # The ordinary query works without the pager hint.
        return


def _database_file_identity(path: str) -> tuple[int, int] | None:
    # A pooled connection keeps its file open, so its inode cannot be reused:
    # a changed (dev, inode) reliably means the database file was replaced.
    try:
        stat = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return (stat.st_dev, stat.st_ino)


def close_idle_connections() -> None:
    global _list_connection_id
    with _IDLE_CONNECTIONS_LOCK:
        idle = [conn for pool in _IDLE_CONNECTIONS.values() for _identity, conn in pool]
        if any(id(conn) == _list_connection_id for conn in idle):
            _list_connection_id = None
        _IDLE_CONNECTIONS.clear()
    for conn in idle:
        try:
            conn.close()
        except sqlite3.Error:
            pass


# Callers that close connections before forking expect none to stay open.
os.register_at_fork(before=close_idle_connections)
atexit.register(close_idle_connections)


class DatabaseSchemaEditor(DjangoSQLiteSchemaEditor):
    # Scoped to this editor, never to a pooled connection or a later migration.
    checked_foreign_keys = False

    def __exit__(self, exc_type, exc_value, traceback):
        if not self.checked_foreign_keys:
            return super().__exit__(exc_type, exc_value, traceback)
        # The migration has checked all affected FKs. Django's SQLite editor
        # otherwise runs an additional collection-wide foreign_key_check with
        # the writer locked. Keep the normal deferred SQL and atomic commit.
        try:
            return BaseDatabaseSchemaEditor.__exit__(self, exc_type, exc_value, traceback)
        finally:
            self.connection.enable_constraint_checking()


class DatabaseWrapper(DjangoSQLiteDatabaseWrapper):
    SchemaEditorClass = DatabaseSchemaEditor

    _idle_pool_key: tuple | None = None
    _connection_file_identity: tuple[int, int] | None = None

    def get_new_connection(self, conn_params):
        global _list_connection_id
        self._idle_pool_key = None
        self._connection_file_identity = None
        if not self.is_in_memory_db():
            key = (os.getpid(), self.alias, tuple(sorted(conn_params.items())), tuple(getattr(self, "init_commands")))
            identity = _database_file_identity(conn_params["database"])
            stale: list[sqlite3.Connection] = []
            conn = None
            with _IDLE_CONNECTIONS_LOCK:
                pool = _IDLE_CONNECTIONS.get(key) or []
                while pool:
                    pooled_identity, pooled_conn = pool.pop()
                    if identity is not None and pooled_identity == identity:
                        conn = pooled_conn
                        break
                    if id(pooled_conn) == _list_connection_id:
                        _list_connection_id = None
                    stale.append(pooled_conn)
            for stale_conn in stale:
                stale_conn.close()
            self._idle_pool_key = key
            if conn is not None:
                self._connection_file_identity = identity
                return conn
        from archivebox.core.domain_grouping import domain_authority_from_key, domain_key_from_url, domain_label_from_key

        conn = super().get_new_connection(conn_params)
        conn.create_function("archivebox_domain_authority", 1, domain_authority_from_key, deterministic=True)
        conn.create_function("archivebox_domain_label", 1, domain_label_from_key, deterministic=True)
        conn.create_function("archivebox_reversed_domain", 1, domain_key_from_url, deterministic=True)
        conn.create_function("archivebox_search_regex", 3, _search_regex, deterministic=True)
        conn.create_function("archivebox_has_saved_output", 1, _has_saved_output, deterministic=True)
        conn.create_function("archivebox_saved_output_prefix", 1, lambda rowid: _saved_output_prefix(conn, rowid))
        if self._idle_pool_key is not None:
            self._connection_file_identity = _database_file_identity(conn_params["database"])
        return conn

    def _close(self):
        global _list_connection_id
        conn = self.connection
        key = self._idle_pool_key
        if conn is not None and key is not None and key[0] == os.getpid() and not self.in_atomic_block:
            identity = _database_file_identity(self.settings_dict["NAME"])
            try:
                # The pathname may have been replaced while this request held
                # the old file open. Never label that handle with the new inode.
                reusable = identity is not None and identity == self._connection_file_identity and not conn.in_transaction
            except sqlite3.Error:
                reusable = False
            if reusable and identity is not None:
                from django.conf import settings
                from archivebox.workers.resource_admission import resource_admission

                # Shrinking every returning connection makes concurrent HTTP
                # requests repeatedly reread the same SQLite pages. Keep those
                # already-resident pages when host/cgroup RAM has headroom beyond
                # the capture reserve. Swap cannot make a hot read cache useful.
                spare = resource_admission.memory_headroom(
                    minimum_free=settings.CONFIG.MEMORY_MIN_FREE,
                    include_swap=False,
                    respect_high=True,
                )
                keep_pages = spare >= 128 * 1024 * 1024
                if id(conn) == _list_connection_id and spare < _LIST_HEADROOM:
                    # Closing releases the private cache and restores the
                    # default for subsequent checkouts without changing CLI settings.
                    _list_connection_id = None
                    return getattr(super(), "_close")()
                previous = None
                with _IDLE_CONNECTIONS_LOCK:
                    pool = _IDLE_CONNECTIONS.setdefault(key, [])
                    if len(pool) < _MAX_IDLE_CONNECTIONS:
                        # Checkout pops the last entry. Keep the most recently
                        # used page cache there so sequential requests retain
                        # their existing cache, even after a concurrent burst.
                        warm = pool and id(pool[-1][1]) == _list_connection_id
                        if warm and spare >= _LIST_HEADROOM:
                            # A burst of small responses must not displace
                            # the warm handle from the next checkout.
                            pool.insert(-1, (identity, conn))
                        else:
                            if pool and (warm or not keep_pages):
                                previous = pool.pop()
                            pool.append((identity, conn))
                    else:
                        reusable = False
                if reusable:
                    if previous is not None:
                        # This handle is exclusively ours while outside the
                        # pool. Release its idle pages without serializing
                        # other requests on the pool lock or changing cache_size.
                        # Its registered functions/settings remain initialized.
                        previous_identity, previous_conn = previous
                        if id(previous_conn) == _list_connection_id:
                            _list_connection_id = None
                            previous_conn.close()
                            return None
                        try:
                            previous_conn.execute("PRAGMA shrink_memory").close()
                        except sqlite3.Error:
                            previous_conn.close()
                        else:
                            with _IDLE_CONNECTIONS_LOCK:
                                # An explicit drain/fork can clear the registry
                                # while pages are being freed. Never recreate it
                                # with a handle removed before that drain.
                                if _IDLE_CONNECTIONS.get(key) is pool and len(pool) < _MAX_IDLE_CONNECTIONS:
                                    pool.insert(0, (previous_identity, previous_conn))
                                    previous_conn = None
                            if previous_conn is not None:
                                previous_conn.close()
                    return None
        if id(conn) == _list_connection_id:
            _list_connection_id = None
        return getattr(super(), "_close")()

    def create_cursor(self, name=None):
        cursor = self.connection.cursor(factory=SQLiteCursorWrapper)
        cursor.db_wrapper = self
        return cursor
