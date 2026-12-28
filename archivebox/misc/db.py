"""
Database utility functions for ArchiveBox.

Post-bootstrap: requires archivebox.config constants and uses Django lazily
(``from django.db import ...`` inside functions). Not safe to import pre-bootstrap.
"""

__package__ = "archivebox.misc"

from functools import lru_cache
from io import StringIO
from pathlib import Path
from typing import TextIO
from typing import Any
import fcntl
import os
import socket
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext, suppress
from sqlite3 import OperationalError as SQLiteOperationalError

from archivebox.config import CONSTANTS
from archivebox.misc.util import enforce_types


# ============================================================================
# Database backend adapter (sqlite / postgresql)
# ============================================================================
# All sqlite-vs-postgres branching in ArchiveBox is centralized in this
# section. Code elsewhere should call these helpers instead of checking
# ``connection.vendor``, building ``DATABASES`` entries, or touching
# ``CONSTANTS.DATABASE_FILE`` directly.


def preview_timed_out(error):
    cause = error.__cause__
    return getattr(cause, "sqlite_errorcode", None) == 9 or getattr(cause, "sqlstate", None) == "57014"


@contextmanager
def preview_query_budget(using, milliseconds=200):
    """Do not let a typed predicate or an unindexed sort monopolize the DB."""
    from django.db import connections, transaction

    connection = connections[using]
    if connection.vendor == "sqlite":
        connection.ensure_connection()
        raw = connection.connection
        deadline = time.monotonic() + milliseconds / 1000
        raw.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1_000)
        try:
            yield
        finally:
            raw.set_progress_handler(None, 0)
    else:
        previous = None
        nested = connection.in_atomic_block
        with transaction.atomic(using=using):
            with connection.cursor() as cursor:
                # SET LOCAL lasts until the outer transaction commits. Restore
                # its deadline on success; PostgreSQL restores it on rollback.
                if nested:
                    cursor.execute("SHOW statement_timeout")
                    previous = cursor.fetchone()[0]
                cursor.execute("SELECT set_config('statement_timeout', %s, true)", [f"{milliseconds}ms"])
                yield
                if previous is not None:
                    cursor.execute("SELECT set_config('statement_timeout', %s, true)", [previous])


@contextmanager
def sqlite_immediate_transaction_mode(using: str):
    """Reserve the SQLite writer when the caller starts its atomic write."""
    from django.db import connections

    connection = connections[using]
    if connection.vendor != "sqlite":
        yield
        return

    connection.ensure_connection()
    previous_mode = getattr(connection, "transaction_mode")
    setattr(connection, "transaction_mode", "IMMEDIATE")
    try:
        yield
    finally:
        setattr(connection, "transaction_mode", previous_mode)


_IS_POSTGRES: bool | None = None


def is_postgres(config: Any | None = None) -> bool:
    """True if this process started with the PostgreSQL database backend."""
    global _IS_POSTGRES

    if _IS_POSTGRES is None:
        if config is None:
            from archivebox.config.common import get_config

            config = get_config()

        _IS_POSTGRES = str(config.DATABASE_ENGINE or "sqlite").strip().lower().startswith("postgres")

    return _IS_POSTGRES


def uses_crawl_claims() -> bool:
    # A stable, explicit identity opts a runner into keeping whole crawls
    # across local takeovers. Either database can serve one or many runners.
    return bool(os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip())


def notify_snapshot_sealed(pk) -> None:
    from django.conf import settings
    from django.db import connection, transaction

    if not settings.ARCHIVE_STORAGE_UPLOAD or connection.vendor != "postgresql":
        return

    def notify():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_notify('archivebox_snapshot_sealed', %s)", [pk.hex])

    # A notification is a wakeup, not the durable record of completion.
    # A listener outage must not undo or misreport an already committed seal.
    transaction.on_commit(notify, robust=True)


@contextmanager
def listen_for_snapshot_seals():
    from selectors import DefaultSelector, EVENT_READ
    from django.conf import settings
    from django.db import connection
    from uuid import UUID

    if not settings.ARCHIVE_STORAGE_UPLOAD or connection.vendor != "postgresql":

        def poll(timeout):
            time.sleep(timeout)
            return set()

        yield poll
        return

    # LISTEN needs a stable session across the worker's close_old_connections
    # calls. Never keep a transaction open while uploading to the bucket.
    with _psycopg_connect() as listener, DefaultSelector() as selector:
        listener.autocommit = True
        listener.execute("LISTEN archivebox_snapshot_sealed")
        selector.register(listener, EVENT_READ)
        ids: set[UUID] = set()

        def receive(event):
            with suppress(ValueError):
                ids.add(UUID(hex=event.payload))

        listener.add_notify_handler(receive)

        def wait(timeout):
            nonlocal ids
            if selector.select(timeout):
                # A full socket can block PostgreSQL halfway through sending a
                # burst. Polling until the socket is momentarily empty races
                # the sender. Consume through a reply on the same connection
                # so psycopg delivers the queued notifications as one batch.
                listener.execute("SELECT 1")
            batch, ids = ids, set()
            return batch

        yield wait


def notify_storage_upload(pk) -> None:
    """Wake readers after the upload claim has been released."""
    notify_db_change(f"storage_{pk.hex}")


def notify_db_change(channel: str) -> None:
    from django.db import connection

    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_notify(%s, '')", [channel])


def wait_for_storage_upload(pk, active: Callable[[], bool], *, recent: bool) -> None:
    """Wait briefly for publication without holding a transaction or polling S3."""
    wait_for_db_change(f"storage_{pk.hex}", active, recent=recent)


def wait_for_db_change(channel: str, active: Callable[[], bool], *, recent: bool = False, timeout: float = 2) -> None:
    from django.db import connection

    if connection.vendor == "postgresql":
        # Subscribe before rechecking the condition so a commit racing
        # with LISTEN cannot leave the consumer asleep.
        channel = connection.ops.quote_name(channel)
        with connection.cursor() as cursor:
            cursor.execute(f"LISTEN {channel}")
            try:
                if recent or active():
                    with (
                        connection.wrap_database_errors,
                        closing(connection.connection.notifies(timeout=timeout, stop_after=1)) as notifications,
                    ):
                        next(notifications, None)
            finally:
                if not connection.connection.closed:
                    cursor.execute(f"UNLISTEN {channel}")
        return

    # SQLite's data_version changes when another connection commits. Only
    # recheck after a change, and close the cursor before sleeping.
    def version():
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA data_version")
            return cursor.fetchone()[0]

    previous = version()
    if not recent and not active():
        return
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(0.1, remaining))
        current = version()
        if current != previous:
            if not active():
                return
            previous = current


def postgres_db_params() -> dict[str, str]:
    """Postgres connection params from config (NAME/USER/PASSWORD/HOST/PORT)."""
    from archivebox.config.common import get_config

    config = get_config()
    name = config.DATABASE_NAME
    # DATABASE_NAME defaults to the sqlite file path; that default makes no
    # sense as a postgres database name, so fall back to 'archivebox'.
    if name == str(CONSTANTS.DATABASE_FILE) or name.endswith(".sqlite3"):
        name = "archivebox"
    return {
        "NAME": name,
        "USER": config.DATABASE_USER,
        "PASSWORD": config.DATABASE_PASSWORD,
        "HOST": config.DATABASE_HOST,
        "PORT": str(config.DATABASE_PORT),
    }


def postgres_connection_options(host: str, connect_timeout: int) -> dict[str, Any]:
    # Bootstrap reads the collection's keys before Django starts. Both must
    # select the writer, even outside Compose. libpq waits once per host, so
    # leave time to reach the last of three hosts within the HTTP pool timeout.
    if "," in host:
        return {"target_session_attrs": "read-write", "connect_timeout": min(2, connect_timeout)}
    return {"connect_timeout": connect_timeout}


def _psycopg_connect(dbname: str | None = None, connect_timeout: int = 5):
    import psycopg

    params = postgres_db_params()
    return psycopg.connect(
        dbname=dbname or params["NAME"],
        user=params["USER"],
        password=params["PASSWORD"] or None,
        host=params["HOST"],
        port=params["PORT"],
        **postgres_connection_options(params["HOST"], connect_timeout),
    )


def database_exists() -> bool:
    """True if this collection's database has been initialized.

    Both backends must have a migration history table. Safe before Django setup.
    """
    if not is_postgres():
        import sqlite3

        # Even an unsuccessful first command can leave a valid but empty
        # SQLite file. Check its schema without creating or changing it.
        path = Path(database_display_location())
        if not path.is_file():
            return False
        with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as db:
            return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='django_migrations'").fetchone() is not None
    try:
        with _psycopg_connect() as conn:
            row = conn.execute("SELECT to_regclass('django_migrations')").fetchone()
            return bool(row and row[0])
    except Exception:
        return False


def load_db_machine_configs(config, *, required=False) -> list[dict]:
    """Read collection settings before Django's app registry exists."""
    import json
    import logging
    import sqlite3

    try:
        if not is_postgres(config) and not Path(config.DATABASE_NAME).exists():
            return []
        with closing(
            _psycopg_connect()
            if is_postgres(config)
            else sqlite3.connect(f"{Path(config.DATABASE_NAME).absolute().as_uri()}?mode=ro", uri=True),
        ) as db:
            if not is_postgres(config) and not db.execute("SELECT 1 FROM sqlite_master WHERE name='machine_machine'").fetchone():
                return []
            configs = [
                json.loads(row[0]) if isinstance(row[0], str) else row[0] for row in db.execute("SELECT config FROM machine_machine")
            ]
        return [value for value in configs if isinstance(value, dict)]
    except Exception as err:
        if required:
            # A new collection has no Machine table yet. A read failure on
            # either backend must never silently drop the bucket or signing key.
            if is_postgres(config):
                from psycopg.errors import UndefinedTable

                if isinstance(err, UndefinedTable):
                    return []
                raise RuntimeError("Cannot load collection settings from PostgreSQL") from err
            raise RuntimeError("Cannot load collection settings from SQLite") from err
        logging.getLogger(__name__).warning("Unable to read collection settings from DB (%s)", type(err).__name__)
        return []


def load_db_secret(config, *, configs=None) -> str | None:
    import logging

    from archivebox.config.common import _environment_config

    if "SECRET_KEY" in _environment_config():
        return None  # Preserve explicit process overrides.
    if configs is None:
        configs = load_db_machine_configs(config)
    try:
        keys = {value["SECRET_KEY"] for value in configs if value.get("_SECRET_KEY_DB") and value.get("SECRET_KEY")}
        if len(keys) > 1:
            raise ValueError("Conflicting collection secrets in Machine.config")
        return next(iter(keys), None)
    except Exception as err:
        logging.getLogger(__name__).warning("Unable to read collection secret from DB; retaining file/env key (%s)", type(err).__name__)
        return None


def database_display_location() -> str:
    """Human-readable location of the database (file path or postgres DSN)."""
    if not is_postgres():
        from archivebox.config.common import get_config

        return str(get_config().DATABASE_NAME)
    params = postgres_db_params()
    return f"postgresql://{params['USER']}@{params['HOST']}:{params['PORT']}/{params['NAME']}"


def ensure_database_ready() -> None:
    """Make sure a database server is reachable before running migrations.

    sqlite: no-op (the file is created on first connection).
    postgres: verify the server accepts connections and create the configured
    database if it does not exist yet. Raises SystemExit with a helpful
    message if the server is unreachable.
    """
    if not is_postgres():
        return

    import psycopg
    from psycopg import sql
    from rich import print as rich_print

    params = postgres_db_params()
    try:
        with _psycopg_connect():
            return
    except psycopg.OperationalError as err:
        # 3D000 invalid_catalog_name: server is up but the database is missing
        if getattr(err, "sqlstate", None) != "3D000" and "does not exist" not in str(err):
            rich_print(f"[red][X] Error: Unable to connect to PostgreSQL at {database_display_location()}[/red]")
            rich_print(f"    {err}")
            rich_print("    [violet]Hint:[/violet] Check ARCHIVEBOX_DATABASE_HOST/PORT/USER/PASSWORD and that the server is running.")
            raise SystemExit(4) from err

    with _psycopg_connect(dbname="postgres") as conn:
        conn.autocommit = True
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(params["NAME"])))
        rich_print(f"    + Created PostgreSQL database {params['NAME']}")


def approximate_row_counts(connection) -> dict[str, int]:
    """Cheap per-table approximate row counts from the backend's optimizer stats.

    sqlite: reads sqlite_stat1 (populated by ANALYZE).
    postgres: reads pg_class.reltuples (maintained by autovacuum/ANALYZE).
    Returns {} on any failure; tables never analyzed may be absent.
    """
    counts: dict[str, int] = {}
    try:
        with connection.cursor() as cursor:
            if connection.vendor == "sqlite":
                cursor.execute("SELECT tbl, stat FROM sqlite_stat1")
                for table, stat in cursor.fetchall():
                    try:
                        counts[str(table)] = int(str(stat).split()[0])
                    except (IndexError, TypeError, ValueError):
                        continue
            elif connection.vendor == "postgresql":
                cursor.execute(
                    """
                    SELECT c.relname, c.reltuples::bigint
                      FROM pg_class c
                      JOIN pg_namespace n ON n.oid = c.relnamespace
                     WHERE c.relkind = 'r'
                       AND n.nspname = current_schema()
                       AND c.reltuples >= 0
                    """,
                )
                counts = {str(table): int(estimate) for table, estimate in cursor.fetchall()}
    except Exception:
        return {}
    return counts


def truncate_overlong_charfields(instance=None, **kwargs) -> None:
    """Clamp a model instance's CharField values to their declared max_length.

    SQLite never enforces VARCHAR(n) limits, so ArchiveBox has always stored
    overlong values (e.g. long crawl labels or page titles) untruncated.
    PostgreSQL enforces them and would raise DataError on save instead.
    Truncating keeps writes succeeding identically on both backends.

    Dual-use: works as a ``pre_save`` receiver (Django passes ``instance=`` and
    ``sender=`` as kwargs; registered in ``CoreConfig.ready()``) and as a plain
    ``truncate_overlong_charfields(obj)`` call for ``bulk_create`` paths, which
    bypass signals.
    """
    from django.db import models as dj_models

    if instance is None:
        return
    for field in instance._meta.local_concrete_fields:
        if isinstance(field, dj_models.CharField) and field.max_length:
            value = getattr(instance, field.attname, None)
            if isinstance(value, str) and len(value) > field.max_length:
                setattr(instance, field.attname, value[: field.max_length])


# --- migration helpers ------------------------------------------------------


def rebuild_models_from_migration_state(apps, schema_editor, app_label: str, model_names: list[str]) -> None:
    """(non-sqlite only) Drop and recreate the given models' tables from the
    current migration state.

    ArchiveBox's historical sqlite migrations rebuild tables with raw SQL that
    intentionally diverges from Django migration state (state-only AddFields
    reconciled by later sqlite rebuilds). Postgres support postdates all of
    them, so a non-sqlite database can never contain legacy data at these
    points in history: every affected table is empty, and dropping + recreating
    it from state is always equivalent, keeping the real schema in lockstep
    with migration state at each divergence point. No-op on sqlite.
    """
    if schema_editor.connection.vendor == "sqlite":
        return
    existing_tables = set(schema_editor.connection.introspection.table_names())
    models = [apps.get_model(app_label, model_name) for model_name in model_names]
    for model in models:
        if model._meta.db_table in existing_tables:
            schema_editor.delete_model(model)
    for model in models:
        schema_editor.create_model(model)


def drop_models_on_postgres(apps, schema_editor, app_label: str, model_names: list[str]) -> None:
    """Reverse companion to ``rebuild_models_from_migration_state``.

    Drops the given models' tables on non-sqlite backends (in the order given,
    so callers pass reverse-dependency order). No-op on sqlite, whose reverse is
    handled by the gated ``RunSQL`` reverse_sql instead.
    """
    if schema_editor.connection.vendor == "sqlite":
        return
    existing_tables = set(schema_editor.connection.introspection.table_names())
    for model_name in model_names:
        model = apps.get_model(app_label, model_name)
        if model._meta.db_table in existing_tables:
            schema_editor.delete_model(model)


def run_db_optimize() -> None:
    """Let SQLite refresh missing or stale planner statistics during idle time.

    An analysis_limit bounds sampled entries, but ANALYZE can still count
    every index page. Do not force that work on unchanged collection history.
    SQLite's optimize policy considers missing statistics and substantial size
    changes, with its own temporary sampling limit on SQLite 3.46 and newer.
    Needed analyses can still require index-page reads in some SQLite builds.
    Older SQLite may ignore unsupported optimize flags; this is best effort
    and must not impose a newer SQLite requirement or force an ANALYZE scan.
    PostgreSQL owns its statistics through autovacuum/autoanalyze.
    """
    from django.db import connection

    if connection.vendor != "sqlite":
        return
    try:
        with connection.cursor() as cursor:
            # Include tables this runner connection has not queried (0x10000)
            # and retain optimize's bounded sampling option (0x10).
            cursor.execute("PRAGMA optimize = 0x10012")
    except Exception:
        # Optional planner maintenance must not prevent queued captures.
        return


def compact_command(cmdline: list[str] | None, fallback: str = "") -> str:
    parts = [str(part) for part in (cmdline or []) if str(part)]
    if not parts:
        return fallback
    for marker in ("archivebox", "daphne", "gunicorn", "uvicorn", "supervisord", "sonic", "node"):
        for idx, part in enumerate(parts):
            if Path(part).name == marker or part == marker:
                return " ".join([Path(parts[idx]).name, *parts[idx + 1 :]])[:220]
    return " ".join([Path(parts[0]).name, *parts[1:]])[:220]


def sqlite_lock_holders(db_path: Path = CONSTANTS.DATABASE_FILE) -> list[str]:
    import psutil

    db_path = db_path.resolve()
    db_sidecars = {
        db_path,
        db_path.with_name(f"{db_path.name}-wal"),
        db_path.with_name(f"{db_path.name}-shm"),
        db_path.with_name(f"{db_path.name}-journal"),
    }
    holders: list[str] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "cmdline", "status"]):
        try:
            open_files = proc.open_files()
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, RuntimeError):
            continue
        for open_file in open_files:
            try:
                open_path = Path(open_file.path).resolve()
            except (OSError, RuntimeError):
                continue
            if open_path in db_sidecars:
                info = proc.info
                cmdline = compact_command(info.get("cmdline"), fallback=info.get("name") or "")
                holders.append(f"pid={info['pid']} ppid={info['ppid']} {info['status']} {cmdline}")
                break
    return holders


def log_sqlite_lock_holders(console: Any, *, db_path: Path = CONSTANTS.DATABASE_FILE, limit: int = 8) -> None:
    holders = sqlite_lock_holders(db_path)
    if holders:
        console.print("[yellow]    DB holders:[/yellow]")
        for holder in holders[:limit]:
            console.print(f"[yellow]    - {holder}[/yellow]")
        if len(holders) > limit:
            console.print(f"[yellow]    ... {len(holders) - limit} more[/yellow]")
    else:
        console.print(f"[yellow]    No local process with {db_path.name} open was visible to this user.[/yellow]")


def sqlite_lock_error(error: BaseException) -> bool:
    from django.db import OperationalError as DjangoOperationalError

    message = str(error).lower()
    return isinstance(error, (SQLiteOperationalError, DjangoOperationalError)) and (
        "database is locked" in message or "database table is locked" in message
    )


def retry_sqlite_locks(action: Callable[[], Any], *, label: str, stderr: TextIO | None = None) -> Any:
    from django.conf import settings
    from django.db import OperationalError, connections
    from rich.console import Console

    console = Console(file=stderr or None, stderr=stderr is None)
    started_at = time.monotonic()
    retry_timeout = settings.CONFIG.SQLITE_LOCK_RETRY_TIMEOUT
    retry_interval = settings.CONFIG.SQLITE_LOCK_RETRY_INTERVAL
    while True:
        try:
            return action()
        except (OperationalError, SQLiteOperationalError) as err:
            if not sqlite_lock_error(err):
                raise
            if retry_timeout:
                remaining = retry_timeout - (time.monotonic() - started_at)
                if remaining <= 0:
                    raise
                sleep_for = min(retry_interval, remaining)
            else:
                sleep_for = retry_interval

        connections.close_all()
        console.print(f"[yellow][*] SQLite database is locked while {label}; retrying in {sleep_for:g}s...[/yellow]")
        log_sqlite_lock_holders(console, db_path=Path(database_display_location()))
        with console.status("[yellow]Waiting for SQLite database lock to clear...[/yellow]", spinner="dots"):
            time.sleep(sleep_for)


@contextmanager
def read_only_connection():
    """Protect incidental writes during view rendering without a long transaction."""
    from django.db import connection

    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            cursor.execute("SET default_transaction_read_only = on")
            restore = "RESET default_transaction_read_only"
        else:
            cursor.execute("PRAGMA query_only")
            restore = "PRAGMA query_only = ON" if cursor.fetchone()[0] else "PRAGMA query_only = OFF"
            cursor.execute("PRAGMA query_only = ON")
        try:
            yield
        finally:
            # The next request may reuse this connection after the upgrade.
            cursor.execute(restore)


def migration_node() -> str:
    return os.environ.get("ARCHIVEBOX_MACHINE_ID", "").strip() or socket.gethostname()


def _migration_label() -> str:
    # PostgreSQL application_name holds at most 63 bytes. Keep the time and
    # release first so a long hostname only truncates the display name.
    return f"abx {int(time.time())} {CONSTANTS.VERSION} {migration_node()}".encode()[:63].decode(errors="ignore")


def migration_in_progress(*, details=False) -> bool | str:
    """Observe the existing migrate lock without joining the queue of migrators."""
    from django.db import connection

    if connection.vendor == "postgresql":
        # The one-bigint advisory key is exposed in pg_locks as two unsigned
        # halves. hashtext returns a signed int32, so its high half sign-extends.
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT pid FROM pg_locks
                    WHERE locktype = 'advisory' AND mode = 'ExclusiveLock' AND granted AND objsubid = 1
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                      AND classid = (hashtext('archivebox.migrate') >> 31)::oid
                      AND objid = hashtext('archivebox.migrate')::oid
            """)
            owner = cursor.fetchone()
            if not owner or not details:
                return bool(owner)
            # The existing progress observer advertises the latest counters
            # on its own session, even when the DDL session is busy.
            prefix = f"abx:{owner[0]} "
            cursor.execute(
                "SELECT pid, application_name FROM pg_stat_activity WHERE datname=current_database() AND (pid=%s OR application_name LIKE %s)",
                [owner[0], prefix + "%"],
            )
            sessions = dict(cursor.fetchall())
            label = sessions.pop(owner[0], "")
            sample = next(iter(sessions.values()), "").removeprefix(prefix)
            return f"{label}\n{sample}".strip() or True

    # The file survives a crash. Only the kernel lock means work is active.
    try:
        with Path(connection.settings_dict["NAME"]).resolve().with_name("migrate.lock").open("rb") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return (lock_file.read(512).decode(errors="replace").strip() if details else "") or True
    except FileNotFoundError:
        return False
    return False


@lru_cache(maxsize=1)
def _migration_reader(path, pid, device, inode):
    import sqlite3

    # A SELECT on the caller's deferred SQLite transaction would pin a WAL
    # snapshot. Another writer could then make its first INSERT fail with
    # SQLITE_BUSY_SNAPSHOT. Follow the database inode across restores/forks.
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, check_same_thread=False)


def collection_read_only() -> bool:
    return bool(migration_in_progress()) or any(migration_state(serving=True)[:2])


def require_writable():
    from django.db import DatabaseError, connection

    try:
        read_only = collection_read_only()
    except DatabaseError:
        # The transfer thread outlives individual requests and DB sessions.
        connection.close_if_unusable_or_obsolete()
        raise
    if read_only:
        raise DatabaseError("Collection is read-only during database maintenance")


def install_write_guard(sender, connection, **kwargs):
    if connection.alias == "default" and _guard_write not in connection.execute_wrappers:
        connection.execute_wrappers.append(_guard_write)


def _guard_write(execute, sql, params, many, context):
    from django.db import DatabaseError
    from archivebox.crawls.locks import crawl_claim_lost, lifecycle_locks_held

    db = context["connection"]
    # Django sends transaction control through the same wrapper. Include
    # bulk writes, raw DML and writable CTEs, which bypass model signals.
    words = str(sql)[:64].split(None, 1)
    command = words[0].upper() if words else ""
    if getattr(db, "_migration_owner", None) is db.connection or command in {
        "SELECT",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
        "PRAGMA",
        "SET",
        "RESET",
        "SHOW",
    }:
        return execute(sql, params, many, context)

    # An already running hook can finish during maintenance. Pause its
    # result before opening a transaction, never with existing row locks.
    wait = db.get_autocommit() and lifecycle_locks_held()
    if command == "BEGIN" and not wait:
        return execute(sql, params, many, context)
    # A startup check can't protect a suspended worker. Serialize only the
    # actual write with schema changes, never a crawl, hook or B2 request.
    postgres = db.vendor == "postgresql"
    if postgres:
        from psycopg import Pipeline

        # PostgreSQL keeps extended-query statements in one implicit transaction
        # until Sync. Fetching the guard results only flushes the pipeline, so
        # the same migration lock covers the write without BEGIN/COMMIT trips.
        # Leave batches, multi-statement SQL and caller-owned transactions alone.
        if not db.get_autocommit():
            scope = nullcontext()
        elif not many and command in {"INSERT", "UPDATE", "DELETE"} and ";" not in str(sql) and Pipeline.is_supported():
            scope = db.connection.pipeline()
        else:
            scope = db.connection.transaction()
    else:
        scope = Path(db.settings_dict["NAME"]).resolve().with_name("migrate.lock").open("a+")

    with db.wrap_database_errors, scope as lock:
        if not postgres:
            try:
                assert lock is not None
                fcntl.flock(lock, fcntl.LOCK_SH if wait else fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise DatabaseError("Database migration in progress") from error
        state = migration_state(serving=True, guard_write=True, wait=wait)
        if wait and crawl_claim_lost():
            raise DatabaseError("Crawl claim expired during database maintenance")
        if any(state[:2]):
            raise DatabaseError("Database migrations do not match this ArchiveBox version")
        return execute(sql, params, many, context)


@contextmanager
def migration_lock(stdout: TextIO | None = None):
    from django.db import connection
    from rich.console import Console

    connection.ensure_connection()
    if connection.vendor == "postgresql":
        # Tie ownership to the actual DDL session. A separate lock session
        # could disconnect while the first migrator was still changing tables.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(hashtext('archivebox.migrate')), current_setting('application_name')")
            previous = cursor.fetchone()[1]
            setattr(connection, "_migration_owner", connection.connection)
            try:
                cursor.execute("SELECT set_config('application_name', %s, false)", [_migration_label()])
                yield
            finally:
                setattr(connection, "_migration_owner", None)
                # manage migrate closes the session itself before returning.
                if not cursor.connection.closed:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtext('archivebox.migrate')), set_config('application_name', %s, false)",
                        [previous],
                    )
        return

    # CLI and server can have private temp directories even on the same
    # host. Every process migrating this file must open the same inode.
    lock_path = Path(database_display_location()).resolve().with_name("migrate.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(exist_ok=True)
    with lock_path.open("r+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Migrations on large SQLite collections can run for hours. Use a
            # kernel lock with no timeout so parallel ArchiveBox commands queue
            # behind the active migrate process instead of racing it.
            console = Console(file=stdout or None, stderr=stdout is None)
            with console.status("[yellow]Waiting for migration lock...[/yellow]", spinner="dots"):
                while True:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(1.0)
        lock_file.truncate(0)
        lock_file.write(_migration_label() + "\n")
        lock_file.flush()
        setattr(connection, "_migration_file", lock_file)
        setattr(connection, "_migration_owner", connection.connection)
        try:
            yield
        finally:
            setattr(connection, "_migration_owner", None)
            setattr(connection, "_migration_file", None)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


# Migration names that previously existed in ArchiveBox's source tree but have
# since been deleted (squashed away, renamed, moved between apps, etc.), plus
# exact older migrations generated in the installed package by v0.6.2's
# startup makemigrations. Those runtime-generated names were never in Git, so
# the deleted-file history alone cannot cover them. DBs
# upgraded incrementally through 0.8.x → 0.9.x dev rcs accumulate rows for
# these in ``django_migrations``; the newer-DB guard added in 65dc2521 would
# otherwise refuse to start with "applied migrations missing from this build"
# and brick beta-tester collections. We deliberately do NOT use Django's
# ``replaces=`` for these because Django's all-or-none replaces semantics
# splits the migration graph when only a *subset* of the replaces list is
# applied (which is exactly what happens for users at different intermediate
# dev branch states). This set is the authoritative compat list — extend it
# when squashing more migrations away. The source-tracked names were generated
# from ``git log --diff-filter=D --name-only`` over each app's migrations/ tree.
HISTORICAL_GHOST_MIGRATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("core", "0069_archiveresultpath"),
        ("core", "0070_backfill_archiveresultpath"),
        # core: 0023→0075 sequence plus every transient dev rename
        ("core", "0002_auto_20190417_0739"),
        ("core", "0006_auto_20200915_2006"),
        # Reported v0.6.2 runtime-generated 0021 migrations; the checked-in
        # replacement only changes ArchiveResult.extractor choices.
        ("core", "0021_auto_20220510_0644"),
        ("core", "0021_auto_20220724_1254"),
        ("core", "0021_auto_20221128_1116"),
        ("core", "0023_alter_archiveresult_options_archiveresult_abid_and_more"),
        ("core", "0023_new_schema"),
        ("core", "0024_auto_20240513_1143"),
        ("core", "0024_b_clear_config_fields"),
        ("core", "0024_c_disable_fk_checks"),
        ("core", "0024_d_fix_crawls_config"),
        ("core", "0024_f_add_snapshot_config"),
        ("core", "0024_snapshot_crawl"),
        ("core", "0025_allow_duplicate_urls_per_crawl"),
        ("core", "0025_alter_archiveresult_uuid"),
        ("core", "0025_cleanup_schema"),
        ("core", "0026_archiveresult_created_archiveresult_created_by_and_more"),
        ("core", "0026_final_field_adjustments"),
        ("core", "0026_remove_archiveresult_output_dir_and_more"),
        ("core", "0027_alter_archiveresult_created_by_and_more"),
        ("core", "0027_alter_archiveresult_hook_name_alter_archiveresult_id_and_more"),
        ("core", "0027_update_snapshot_ids"),
        ("core", "0028_alter_archiveresult_uuid"),
        ("core", "0028_snapshot_fs_version"),
        ("core", "0029_alter_archiveresult_id"),
        ("core", "0029_archiveresult_hook_fields"),
        ("core", "0030_alter_archiveresult_uuid"),
        ("core", "0030_migrate_output_field"),
        ("core", "0031_alter_archiveresult_id_alter_archiveresult_uuid_and_more"),
        ("core", "0031_snapshot_parent_snapshot"),
        ("core", "0032_alter_archiveresult_binary_and_more"),
        ("core", "0032_alter_archiveresult_id"),
        ("core", "0033_rename_extractor_add_hook_name"),
        ("core", "0033_rename_id_archiveresult_old_id"),
        ("core", "0034_alter_archiveresult_old_id_alter_archiveresult_uuid"),
        ("core", "0034_snapshot_current_step"),
        ("core", "0035_remove_archiveresult_uuid_archiveresult_id"),
        ("core", "0035_snapshot_crawl_non_nullable_remove_created_by"),
        ("core", "0036_alter_archiveresult_id_alter_archiveresult_old_id"),
        ("core", "0036_remove_archiveresult_created_by"),
        ("core", "0037_remove_archiveresult_output_dir_and_more"),
        ("core", "0037_rename_id_snapshot_old_id"),
        ("core", "0038_fix_missing_columns"),
        ("core", "0038_rename_uuid_snapshot_id"),
        ("core", "0039_fix_num_uses_values"),
        ("core", "0039_rename_snapshot_archiveresult_snapshot_old"),
        ("core", "0040_archiveresult_snapshot"),
        ("core", "0041_alter_archiveresult_snapshot_and_more"),
        ("core", "0042_remove_archiveresult_snapshot_old"),
        ("core", "0043_alter_archiveresult_snapshot_alter_snapshot_id_and_more"),
        ("core", "0044_alter_archiveresult_snapshot_alter_tag_uuid_and_more"),
        ("core", "0045_alter_snapshot_old_id"),
        ("core", "0046_alter_archiveresult_snapshot_alter_snapshot_id_and_more"),
        ("core", "0047_alter_snapshottag_unique_together_and_more"),
        ("core", "0048_alter_archiveresult_snapshot_and_more"),
        ("core", "0049_rename_snapshot_snapshottag_snapshot_old_and_more"),
        ("core", "0050_alter_snapshottag_snapshot_old"),
        ("core", "0051_snapshottag_snapshot_alter_snapshottag_snapshot_old"),
        ("core", "0052_alter_snapshottag_unique_together_and_more"),
        ("core", "0053_remove_snapshottag_snapshot_old"),
        ("core", "0054_alter_snapshot_timestamp"),
        ("core", "0055_alter_tag_slug"),
        # Dev-only progress indexes removed in favor of existing-index queries.
        ("core", "0056_progress_covering_indexes"),
        ("core", "0056_remove_tag_uuid"),
        ("core", "0057_rename_id_tag_old_id"),
        ("core", "0058_alter_tag_old_id"),
        ("core", "0059_tag_id"),
        ("core", "0060_alter_tag_id"),
        ("core", "0061_rename_tag_snapshottag_old_tag_and_more"),
        ("core", "0062_alter_snapshottag_old_tag"),
        ("core", "0063_snapshottag_tag_alter_snapshottag_old_tag"),
        ("core", "0064_alter_snapshottag_unique_together_and_more"),
        ("core", "0065_remove_snapshottag_old_tag"),
        ("core", "0066_alter_snapshottag_tag_alter_tag_id_alter_tag_old_id"),
        ("core", "0067_alter_snapshottag_tag"),
        ("core", "0068_alter_archiveresult_options"),
        ("core", "0069_alter_archiveresult_created_alter_snapshot_added_and_more"),
        ("core", "0070_alter_archiveresult_created_by_alter_snapshot_added_and_more"),
        ("core", "0071_remove_archiveresult_old_id_remove_snapshot_old_id_and_more"),
        ("core", "0072_rename_added_snapshot_bookmarked_at_and_more"),
        ("core", "0073_rename_created_archiveresult_created_at_and_more"),
        ("core", "0074_alter_snapshot_downloaded_at"),
        ("core", "0075_crawl"),
        ("core", "0075_archiveresult_retry_at"),
        ("core", "0076_snapshot_crawl_snapshot_retry_at_snapshot_status_and_more"),
        # api: pre-squash 0001_squashed plus 0002→0009 chain
        ("api", "0001_squashed"),
        ("api", "0002_alter_apitoken_options"),
        ("api", "0002_alter_outboundwebhook_options_and_more"),
        ("api", "0003_alter_apitoken_created_by_and_more"),
        ("api", "0003_rename_user_apitoken_created_by_apitoken_abid_and_more"),
        ("api", "0004_alter_apitoken_id_alter_apitoken_uuid"),
        ("api", "0004_rename_user_apitoken_created_by_apitoken_modified_and_more"),
        ("api", "0005_remove_apitoken_uuid_remove_outboundwebhook_uuid_and_more"),
        ("api", "0006_remove_outboundwebhook_uuid_apitoken_id_and_more"),
        ("api", "0007_alter_apitoken_created_by"),
        ("api", "0008_alter_apitoken_created_alter_apitoken_created_by_and_more"),
        ("api", "0009_rename_created_apitoken_created_at_and_more"),
        # machine: pre-squash 0001_squashed plus transient 0002→0005 renames
        ("machine", "0001_squashed"),
        ("machine", "0002_alter_dependency_bin_name_and_more"),
        ("machine", "0002_alter_machine_stats_installedbinary"),
        ("machine", "0002_process_parent_and_type"),
        ("machine", "0002_rename_custom_cmds_to_overrides"),
        ("machine", "0003_alter_dependency_id_alter_installedbinary_dependency_and_more"),
        ("machine", "0003_alter_installedbinary_options_and_more"),
        ("machine", "0004_alter_installedbinary_abspath_and_more"),
        ("machine", "0004_drop_dependency_table"),
        ("machine", "0004_rename_installedbinary_to_binary"),
        ("machine", "0005_binary_binproviders_binary_output_dir_and_more"),
        # crawls: transient dev renames around the seed-model removal
        ("crawls", "0002_delete_outlink"),
        ("crawls", "0002_drop_seed_model"),
        ("crawls", "0002_upgrade_to_0_9_0"),
        ("crawls", "0003_alter_crawl_output_dir"),
        ("crawls", "0004_alter_crawl_output_dir"),
        ("crawls", "0005_drop_seed_id_column"),
        ("crawls", "0006_alter_crawl_config_alter_crawl_output_dir_and_more"),
    },
)


@lru_cache(maxsize=1)
def _migration_files(app_labels):
    # A running process serves the build it imported, even when a different
    # image has already upgraded the collection.
    from importlib import import_module
    from pkgutil import iter_modules

    from django.db.migrations.loader import MigrationLoader

    disk_names = set()
    for app_label in app_labels:
        module_name, explicit = MigrationLoader.migrations_module(app_label)
        if module_name is None:
            continue
        try:
            module = import_module(module_name)
        except ModuleNotFoundError as error:
            if explicit or "migrations" in (error.name or "").split("."):
                continue
            raise
        if not hasattr(module, "__path__") or (getattr(module, "__file__", None) is None and not isinstance(module.__path__, list)):
            continue
        disk_names.update(
            (app_label, name) for _, name, is_package in iter_modules(module.__path__) if not is_package and name[0] not in "_~"
        )
    return disk_names


def migration_name(label: str) -> str:
    """Expand an abbreviated PostgreSQL progress label when unambiguous."""
    from django.apps import apps

    app, _, number = label.partition(".")
    if number.isdigit():
        files = _migration_files(frozenset(config.label for config in apps.get_app_configs()))
        names = [name for owner, name in files if owner == app and name.startswith(number + "_")]
        if len(names) == 1:
            return f"{app}.{names[0]}"
    return label


def _migration_history(*, serving=False, guard_write=False, wait=False):
    """Return the history needing Django's replacement-aware graph, or None for an exact match."""
    from django.apps import apps
    from django.db import DatabaseError, connection
    from django.db.migrations.recorder import MigrationRecorder

    app_labels = frozenset(app_config.label for app_config in apps.get_app_configs())
    if serving:
        # A running server already has django_migrations. Read only the two
        # columns we compare, without introspecting tables or retrying locks.
        connection.ensure_connection()
        reader = connection.connection
        if connection.vendor == "sqlite" and reader.in_transaction and not getattr(connection, "is_in_memory_db")():
            path = Path(connection.settings_dict["NAME"]).resolve()
            info = path.stat()
            reader = _migration_reader(path, os.getpid(), info.st_dev, info.st_ino)
        history = "SELECT app, name FROM django_migrations"
        if guard_write and connection.vendor == "postgresql":
            # These must be separate statements so READ COMMITTED sees any
            # migrations that finished while the first statement waited.
            lock = "pg_advisory_xact_lock_shared" if wait else "pg_try_advisory_xact_lock_shared"
            guard = f"SELECT {lock}(hashtext('archivebox.migrate'))"
            with connection.wrap_database_errors, connection.connection.cursor() as cursor:
                if connection.connection.info.pipeline_status:
                    # Extended queries allow one statement per cursor. Queue
                    # both before reading either to share a network round trip.
                    with connection.connection.cursor() as check:
                        check.execute(guard, prepare=False)
                        cursor.execute(history, prepare=False)
                        acquired = wait or check.fetchone()[0]
                else:
                    cursor.execute(guard + "; " + history, prepare=False)
                    acquired = wait or cursor.fetchone()[0]
                    cursor.nextset()
                if not acquired:
                    raise DatabaseError("Database migration in progress")
                recorded = set(cursor.fetchall())
        else:
            with connection.wrap_database_errors, closing(reader.cursor()) as cursor:
                cursor.execute(history)
                recorded = set(cursor.fetchall())
    else:
        recorded = retry_sqlite_locks(
            lambda: set(MigrationRecorder(connection).applied_migrations()),
            label="checking applied migrations",
        )
    recorded = {(app, name) for app, name in recorded if app in app_labels}
    disk_names = _migration_files(app_labels)

    # The usual startup has every shipped migration recorded, including the
    # squash and its originals. Listing names proves no work is pending without
    # importing historical model definitions and constructing their operations.
    # Any difference needs Django's full replacement-aware graph below: a new
    # squash, partial upgrade, removed original, or downgrade is never guessed.
    if disk_names <= recorded and recorded - disk_names <= HISTORICAL_GHOST_MIGRATIONS:
        return None
    return app_labels, recorded


@enforce_types
def migration_state(
    out_dir: Path = CONSTANTS.DATA_DIR,
    *,
    record_replacements: bool = False,
    serving: bool = False,
    guard_write: bool = False,
    wait: bool = False,
) -> tuple[list[str], list[str], dict[str, str]]:
    """Cheaply compare migration files to django_migrations without invoking migrate."""
    from django.db import connection
    from django.db.migrations.loader import MigrationLoader

    history = _migration_history(serving=serving, guard_write=guard_write, wait=wait)
    if history is None:
        return [], [], {}
    app_labels, recorded = history

    # Django resolves replacements against the actual applied history: a fresh
    # collection uses the squash, a partial upgrade uses the originals, and a
    # completed original chain already satisfies its replacement. Comparing
    # filenames alone would repeatedly try to migrate healthy collections.
    def load_graph():
        return MigrationLoader(connection, ignore_no_migrations=True)

    loader = load_graph() if serving else retry_sqlite_locks(load_graph, label="checking applied migrations")
    applied = set(loader.applied_migrations)
    disk_migrations: set[tuple[str, str]] = set()
    # Names that any current migration declares it ``replaces=``. Whether or
    # not we use ``replaces=`` today, supporting it costs nothing and keeps
    # the checker honest if a future migration adopts it.
    squashed_replaced: set[tuple[str, str]] = set()
    for (app_label, migration_name), migration in loader.disk_migrations.items():
        disk_migrations.add((app_label, migration_name))
        for replaced_app, replaced_name in migration.replaces or ():
            squashed_replaced.add((replaced_app, replaced_name))

    applied = {(app, name) for app, name in applied if app in app_labels}
    pending = [f"{app}.{name}" for app, name in sorted(set(loader.graph.nodes) - applied)]
    missing_pairs = sorted(applied - disk_migrations - squashed_replaced - HISTORICAL_GHOST_MIGRATIONS)
    missing_from_code = [f"{app}.{name}" for app, name in missing_pairs]
    if record_replacements and not pending and not missing_from_code and set(loader.replacements) - recorded:
        from django.db.migrations.executor import MigrationExecutor

        # A newly shipped squash can already be satisfied by its originals.
        # Django's normal migrate bookkeeping records that fact without running
        # schema operations. Do it once during writable CLI startup so later
        # processes can use the filename check instead of rebuilding this graph.
        # Read-only callers and incomplete/newer schemas never write here.
        MigrationExecutor(connection).check_replacements()
    rollback_targets = {
        app: (
            max(name for disk_app, name in disk_migrations if disk_app == app)
            if any(disk_app == app for disk_app, _name in disk_migrations)
            else "zero"
        )
        for app, _name in missing_pairs
    }
    return pending, missing_from_code, rollback_targets


@enforce_types
def pending_migrations(out_dir: Path = CONSTANTS.DATA_DIR) -> list[str]:
    """Return migration files on disk that have not been applied yet."""
    pending, _missing_from_code, _rollback_targets = migration_state(out_dir=out_dir)
    return pending


def _record_label_only_migrations() -> list[str]:
    """Only skip SQLite collection scans for proven display-name-only plans."""
    from django.db import connection
    from django.db.migrations import AlterModelOptions, Migration
    from django.db.migrations.executor import MigrationExecutor

    if connection.vendor != "sqlite":
        return []
    executor = MigrationExecutor(connection)
    if executor.loader.detect_conflicts():
        return []
    targets = executor.loader.graph.leaf_nodes()
    plan = executor.migration_plan(targets)
    if not plan or any(
        backwards
        or migration.replaces
        or type(migration).apply is not Migration.apply
        or type(migration).mutate_state is not Migration.mutate_state
        or not migration.operations
        or any(type(operation) is not AlterModelOptions for operation in migration.operations)
        for migration, backwards in plan
    ):
        return []

    executor.loader.check_consistent_history(connection)
    # Use the same applied-state builder as Django's migrate(), not state
    # reconstructed from the current models or from unapplied dependencies.
    applied_state = getattr(executor, "_create_project_state")(with_applied_migrations=True)
    trial_state = applied_state.clone()
    labels = {"verbose_name", "verbose_name_plural"}

    def non_label_options(options):
        return {key: value for key, value in options.items() if key not in labels}

    for migration, _ in plan:
        for operation in migration.operations:
            key = migration.app_label, getattr(operation, "name_lower")
            before = non_label_options(trial_state.models[key].options)
            operation.state_forwards(migration.app_label, trial_state)
            # AlterModelOptions can remove old options not present in options;
            # inspect the real change rather than trusting the input keys.
            if before != non_label_options(trial_state.models[key].options):
                return []

    # Even a no-op schema editor runs a full SQLite foreign_key_check on
    # exit. Record the exact checked Django plan without entering it.
    executor.migrate(targets, plan=plan, state=applied_state, fake=True)
    return [f"Recorded {migration.app_label}.{migration.name} (display labels only)." for migration, _ in plan]


@enforce_types
def apply_migrations(
    out_dir: Path = CONSTANTS.DATA_DIR,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    verbosity: int = 1,
) -> list[str]:
    """Apply pending Django migrations"""
    from django.core.management import call_command

    # Every container starts with init. An exclusive lock, even for a no-op,
    # interrupts peer uploads and turns the whole site read-only. Only skip
    # when every migration (including replacement records) already matches.
    # A peer in progress still owns the lock and we must recheck after it.
    if not migration_in_progress() and _migration_history() is None:
        return []
    with migration_lock(stdout=stderr or stdout):
        # A completed original chain still needs Django's replacement record.
        # Keep init's no-schema-work fast path, but finish that bookkeeping so
        # the next server start can compare filenames without loading the graph.
        pending, missing, _ = migration_state(out_dir=out_dir, record_replacements=True)
        # A newer node may have finished upgrading while this init waited.
        if missing:
            raise RuntimeError(f"Database upgraded by a newer ArchiveBox release: {missing[0]}")
        if not pending:
            return []
        if recorded := _record_label_only_migrations():
            return recorded

        output = stdout if stdout is not None else StringIO()
        # Do not replay a whole migration run on an arbitrary lock error.
        # Django records completed migrations; the next explicit run resumes.

        call_command("migrate", interactive=False, database="default", stdout=output, stderr=stderr, verbosity=verbosity)
        if isinstance(output, StringIO):
            return [line.strip() for line in output.getvalue().splitlines() if line.strip()]
        return []
