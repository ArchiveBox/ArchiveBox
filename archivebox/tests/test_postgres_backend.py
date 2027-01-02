#!/usr/bin/env python3
"""
End-to-end tests for the PostgreSQL database backend (DATABASE_ENGINE=postgres).

Spins up a real throwaway PostgreSQL cluster (initdb + pg_ctl) for the module,
then exercises real archivebox CLI flows against it: init, status, re-init,
add --index-only, list, remove, and a full schema-vs-models parity check.

Requires PostgreSQL server binaries (initdb/pg_ctl) to be installed.
"""

from archivebox.tests import require
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import LiteralString

import pytest

from .conftest import cli_env, run_archivebox_cmd, run_queued_crawls


def _find_pg_bindir() -> Path:
    """Locate PostgreSQL server binaries (initdb) on this machine."""
    initdb_on_path = shutil.which("initdb")
    if initdb_on_path:
        return Path(initdb_on_path).resolve().parent
    candidates = []
    for base in (Path("/usr/lib/postgresql"), Path("/opt/homebrew/opt"), Path("/usr/local/opt"), Path("/opt/homebrew/Cellar/postgresql")):
        if base.is_dir():
            for sub in sorted(base.iterdir(), reverse=True):
                initdb = sub / "bin" / "initdb"
                if initdb.is_file():
                    candidates.append(initdb.parent)
    assert candidates, "PostgreSQL server binaries (initdb) are required for test_postgres_backend tests"
    return candidates[0]


PG_TEST_USER = "abxtest"


@pytest.fixture(scope="module")
def pg_server():
    """A real throwaway PostgreSQL server for the whole test module."""
    yield from _pg_server()


@pytest.fixture(scope="module")
def pg_peer():
    yield from _pg_server()


def _pg_server():
    bindir = _find_pg_bindir()
    workdir = Path(tempfile.mkdtemp(prefix="abx-pg-test-"))
    datadir = workdir / "data"
    logfile = workdir / "server.log"
    port = 5432

    # postgres refuses to run as root; when the suite runs as root (e.g. in a
    # dev container), run the server as the system postgres user instead.
    run_as_postgres_user = os.geteuid() == 0
    if run_as_postgres_user:
        workdir.chmod(0o755)
        shutil.chown(workdir, user="postgres")

    def pg_cmd(args: list[str]) -> subprocess.CompletedProcess:
        if run_as_postgres_user:
            full = ["su", "postgres", "-s", "/bin/sh", "-c", shlex.join(args)]
        else:
            full = args
        return subprocess.run(full, capture_output=True, text=True, check=False, timeout=120)

    result = pg_cmd([str(bindir / "initdb"), "-D", str(datadir), "-E", "UTF8", "-A", "trust", "-U", PG_TEST_USER])
    assert result.returncode == 0, f"initdb failed: {result.stderr}"

    # Each xdist worker has a private socket directory, so clusters do not
    # compete for a TCP port while initdb runs.
    server_opts = shlex.join(
        ["-p", str(port), "-k", str(workdir), "-c", "listen_addresses=", "-c", "fsync=off", "-c", "synchronous_commit=off"],
    )
    result = pg_cmd([str(bindir / "pg_ctl"), "-D", str(datadir), "-l", str(logfile), "-o", server_opts, "-w", "start"])
    assert result.returncode == 0, f"pg_ctl start failed: {result.stderr}\n{logfile.read_text() if logfile.exists() else ''}"

    try:
        yield {"host": str(workdir), "port": port, "user": PG_TEST_USER}
    finally:
        pg_cmd([str(bindir / "pg_ctl"), "-D", str(datadir), "-m", "immediate", "stop"])
        shutil.rmtree(workdir, ignore_errors=True)


def pg_cli_env(pg_server: dict, dbname: str, **extra) -> dict:
    env = cli_env(**extra)
    env.update(
        {
            "ARCHIVEBOX_DATABASE_ENGINE": "postgres",
            "ARCHIVEBOX_DATABASE_HOST": pg_server["host"],
            "ARCHIVEBOX_DATABASE_PORT": str(pg_server["port"]),
            "ARCHIVEBOX_DATABASE_USER": pg_server["user"],
            "ARCHIVEBOX_DATABASE_NAME": dbname,
        },
    )
    return env


def unique_dbname() -> str:
    return f"abx_test_{uuid.uuid4().hex[:12]}"


def pg_query(pg_server: dict, dbname: str, query: LiteralString) -> list[tuple]:
    import psycopg

    with psycopg.connect(host=pg_server["host"], port=pg_server["port"], user=pg_server["user"], dbname=dbname) as conn:
        return conn.execute(query).fetchall()


def test_postgres_autocommit_write_keeps_migration_guard_until_sync(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname(), disable_extractors=True)
    init = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert init.returncode == 0, init.stderr
    check = """
from django.db import connection, IntegrityError
from psycopg import pq

def observe(execute, sql, params, many, context):
    # The Django wrapper runs inside the migration guard, before sending DML.
    assert connection.connection.info.pipeline_status == pq.PipelineStatus.ON
    return execute(sql, params, many, context)

with connection.cursor() as cursor:
    cursor.execute("CREATE TEMP TABLE guarded (id integer PRIMARY KEY, protected boolean NOT NULL)")
    with connection.execute_wrapper(observe):
        # The guard must still be held when PostgreSQL evaluates the INSERT.
        cursor.execute('''INSERT INTO guarded SELECT %s, EXISTS (
            SELECT FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory'
            AND mode = 'ShareLock' AND granted AND objid = hashtext('archivebox.migrate')::oid
        ) RETURNING protected''', [1])
    assert cursor.rowcount == 1 and cursor.fetchone() == (True,)
    assert connection.connection.info.transaction_status == pq.TransactionStatus.IDLE
    try:
        cursor.execute('INSERT INTO guarded VALUES (%s, false)', [1])
    except IntegrityError:
        pass
    else:
        raise AssertionError("Duplicate write succeeded")
    cursor.execute('UPDATE guarded SET protected = false WHERE id = %s', [1])
    assert cursor.rowcount == 1
    cursor.execute('SELECT * FROM guarded')
    assert cursor.fetchall() == [(1, False)]
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, result.stderr


def test_postgres_multihost_skips_read_only_server(pg_server, pg_peer, tmp_path):
    import psycopg
    from psycopg import sql

    dbname = unique_dbname()
    with psycopg.connect(**pg_peer, dbname="postgres", autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
        db.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only = on").format(sql.Identifier(dbname)))
    env = pg_cli_env(pg_server, dbname, disable_extractors=True)
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    env.pop("PGTARGETSESSIONATTRS", None)
    env["ARCHIVEBOX_DATABASE_HOST"] = f"{pg_peer['host']},{pg_server['host']}"
    check = """
from archivebox.misc.db import _psycopg_connect
from django.db import connection

with _psycopg_connect() as db:
    assert db.execute("SHOW transaction_read_only").fetchone() == ("off",)
with connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM core_snapshot")
    assert cursor.fetchone() == (0,)
"""
    run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env, check=True)


def test_postgres_readiness_requires_writer(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname(), disable_extractors=True)
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    env["PGOPTIONS"] = "-c default_transaction_read_only=on"
    check = """
from django.test import Client
client = Client(HTTP_HOST="admin.archivebox.localhost:8000")
assert client.get("/health/").status_code == 200
response = client.get("/ready/")
assert response.status_code == 503, response.status_code
assert response["Retry-After"] == "5"
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("multihost", [False, True])
def test_postgres_http_worker_reuses_connections_across_request_threads(pg_server, pg_peer, tmp_path, multihost):
    import sys

    env = pg_cli_env(pg_server, unique_dbname(), disable_extractors=True)
    if multihost:
        env["ARCHIVEBOX_DATABASE_HOST"] = f"{pg_server['host']},{pg_peer['host']}"
        env.pop("PGTARGETSESSIONATTRS", None)
    else:
        env["PGTARGETSESSIONATTRS"] = "read-write"
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, result.stderr

    probe = """
import time
from concurrent.futures import ThreadPoolExecutor
from archivebox.workers.http_server import WorkerApplication
from django.db import connection

WorkerApplication.load()

def query():
    # Django closes a distinct thread-local wrapper at the end of each ASGI
    # request. The PostgreSQL session should survive that boundary, idle.
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid(), count(*) FROM core_snapshot")
            return cursor.fetchone()
    finally:
        connection.close()

try:
    with ThreadPoolExecutor(max_workers=1) as first:
        pid, count = first.submit(query).result()
        assert count == 0
        with ThreadPoolExecutor(max_workers=1) as second:
            assert second.submit(query).result() == (pid, count)

        # After the burst, even a quiet worker must return the session to
        # PostgreSQL so unrelated workers and CLI commands can connect.
        deadline = time.monotonic() + 15
        while connection.pool.get_stats()["pool_size"] and time.monotonic() < deadline:
            time.sleep(0.1)
        assert connection.pool.get_stats()["pool_size"] == 0
        new_pid, new_count = first.submit(query).result()
        assert new_pid != pid and new_count == count

        # A live session can stop accepting writes after it joined the pool.
        with connection.cursor() as cursor:
            cursor.execute("SET default_transaction_read_only = on")
        connection.close()
        replacement_pid, replacement_count = first.submit(query).result()
        assert replacement_pid != new_pid and replacement_count == count
finally:
    WorkerApplication.shutdown()
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_postgres_http_worker_releases_connection_before_remote_download(pg_server, tmp_path):
    import sys

    env = pg_cli_env(pg_server, unique_dbname(), disable_extractors=True)
    init = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert init.returncode == 0, init.stderr
    probe = """
import sys
from pathlib import Path
from threading import Semaphore
from archivebox.workers.http_server import WorkerApplication

WorkerApplication.load()
from archivebox import tests
from archivebox.core.models import Snapshot
from archivebox.core.routes_util import get_snapshot_host
from archivebox.crawls.models import Crawl
from archivebox.storage.backends import archive_storage
from archivebox.storage.models import File
from django.conf import settings
from django.db import connection
from django.test import Client, override_settings
from django_filesystem_migrations.storage import _downloads

bucket = Path.cwd() / "bucket"
backend = dict(BACKEND="django.core.files.storage.FileSystemStorage", OPTIONS=dict(location=bucket))
with override_settings(ARCHIVE_STORAGE_CACHE_MAX_BYTES=1024**2, STORAGES=dict(settings.STORAGES, archive_remote=backend)):
    crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS":"public"}, status="sealed", retry_at=None)
    key = (snapshot.output_dir / "screenshot/screenshot.png").relative_to(archive_storage().location).as_posix()
    image = (Path(tests.__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
    File.objects.bulk_create([File(snapshot=snapshot, path=key, size=len(image))])
    (bucket / key).parent.mkdir(parents=True)
    (bucket / key).write_bytes(image)

    # Inspect the actual semaphore boundary. Checking only after consuming
    # the response would miss the connection held while waiting for I/O.
    held = []
    def observe(frame, event, arg):
        if event == "call" and frame.f_code is Semaphore.acquire.__code__ and frame.f_locals["self"] is _downloads:
            held.append(connection.connection is not None)
    sys.setprofile(observe)
    try:
        response = Client().get("/screenshot/screenshot.png?raw=1", headers={"Host": get_snapshot_host(str(snapshot.pk))})
    finally:
        sys.setprofile(None)
    assert response.status_code == 200, response.status_code
    assert b"".join(response.streaming_content) == image
    assert connection.connection is None
    assert held == [False], held
WorkerApplication.shutdown()
"""
    result = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr


def test_init_creates_postgres_schema(pg_server, tmp_path):
    """Fresh init against postgres should create the database + full schema, and no sqlite file."""
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname)

    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Init failed: {result.stderr}\n{result.stdout}"

    assert not (tmp_path / "index.sqlite3").exists(), "sqlite file should not be created when using postgres"
    assert (tmp_path / "archive").is_dir(), "Archive dir not created"

    (applied_migrations,) = pg_query(pg_server, dbname, "SELECT COUNT(*) FROM django_migrations")[0]
    assert applied_migrations > 50, f"Expected all migrations applied, got {applied_migrations}"

    for table in ("core_snapshot", "core_archiveresult", "core_tag", "crawls_crawl", "machine_machine", "api_apitoken", "personas_persona"):
        (regclass,) = pg_query(pg_server, dbname, f"SELECT to_regclass('{table}')")[0]
        assert regclass == table, f"Table {table} missing from postgres schema"

    stored = pg_query(pg_server, dbname, "SELECT config FROM machine_machine")[0][0]
    assert stored["_SECRET_KEY_DB"] and stored["SECRET_KEY"]
    assert "SECRET_KEY" not in (tmp_path / "ArchiveBox.conf").read_text()
    restarted = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(restarted.stdout, str)
    assert restarted.returncode == 0, restarted.stderr
    assert pg_query(pg_server, dbname, "SELECT config FROM machine_machine")[0][0]["SECRET_KEY"] == stored["SECRET_KEY"]
    assert "SECRET_KEY" not in (tmp_path / "ArchiveBox.conf").read_text()


def test_postgres_schema_matches_models(pg_server, tmp_path):
    """Every model column must exist in postgres and vice versa (no state/schema drift)."""
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname)

    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    parity_script = (
        "from django.apps import apps\n"
        "from django.db import connection\n"
        "problems = []\n"
        "with connection.cursor() as cursor:\n"
        "    tables = set(connection.introspection.table_names(cursor))\n"
        "    for model in apps.get_models(include_auto_created=True):\n"
        "        meta = model._meta\n"
        "        if not meta.managed or meta.proxy:\n"
        "            continue\n"
        "        if meta.db_table not in tables:\n"
        "            problems.append(f'missing table {meta.db_table}')\n"
        "            continue\n"
        "        db_cols = {col.name for col in connection.introspection.get_table_description(cursor, meta.db_table)}\n"
        "        model_cols = {field.column for field in meta.local_concrete_fields}\n"
        "        for col in sorted(model_cols - db_cols):\n"
        "            problems.append(f'{meta.db_table}: missing column {col}')\n"
        "        for col in sorted(db_cols - model_cols):\n"
        "            problems.append(f'{meta.db_table}: extra column {col}')\n"
        "print('SCHEMA_PROBLEMS=' + repr(sorted(problems)))\n"
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", parity_script], cwd=tmp_path, env=env, timeout=120)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"manage shell failed: {result.stderr}"
    assert "SCHEMA_PROBLEMS=[]" in result.stdout, f"Postgres schema diverges from models:\n{result.stdout}\n{result.stderr}"

    result = run_archivebox_cmd(["manage", "makemigrations", "--check", "--dry-run"], cwd=tmp_path, env=env, timeout=120)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Model state does not match migrations: {result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_configset_delete_uses_process_index(request, tmp_path, engine):
    # Select the engine before Django starts. A SQLite filename alone cannot
    # switch the test process away from its configured PostgreSQL connection.
    env = (
        pg_cli_env(request.getfixturevalue("pg_server"), unique_dbname())
        if engine == "postgres"
        else cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_DATABASE_NAME=str(tmp_path / "index.sqlite3"))
    )
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True, timeout=300)
    check = """
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test.utils import CaptureQueriesContext
from archivebox.machine.models import ConfigSet, Process
from archivebox.misc.db import migration_lock

saved = ConfigSet.objects.create(created_from_label="Process.env", config={"TIMEOUT": "42"})
hook = Process.objects.create(machine=saved.machine, config_set=saved)

def indexed():
    with connection.cursor() as cursor:
        if connection.vendor == "sqlite":
            # Explain the actual FK check. ConfigSet.process finds writers,
            # while deleting a ConfigSet must find every consumer.
            cursor.execute("EXPLAIN QUERY PLAN DELETE FROM machine_configset WHERE id = %s", [saved.pk.hex])
            return any("mach_proc_config_set_idx" in row[3] for row in cursor.fetchall() if "machine_process" in row[3])
        # PostgreSQL can prefer a sequential scan on a tiny test collection.
        # Check the actual index column, validity and predicate instead.
        cursor.execute('''
            SELECT indisvalid, pg_get_indexdef(indexrelid, 1, true), pg_get_expr(indpred, indrelid)
            FROM pg_index WHERE indrelid = 'machine_process'::regclass AND indexrelid = to_regclass('mach_proc_config_set_idx')
        ''')
        rows = cursor.fetchall()
        if rows:
            assert rows == [(True, "config_set_id", "(config_set_id IS NOT NULL)")], rows
        return bool(rows)

assert indexed()
# Only the migration owner may write after rolling back the schema.
with migration_lock(), CaptureQueriesContext(connection) as queries:
    MigrationExecutor(connection).migrate([("machine", "0025_remove_process_url")])
    assert not indexed()
    MigrationExecutor(connection).migrate([("machine", "0026_process_config_set_index")])
assert not any("PRAGMA foreign_key_check" in q["sql"] for q in queries)
assert indexed()
assert Process.objects.get(pk=hook.pk).env["TIMEOUT"] == "42"
print(connection.vendor)
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, result.stderr
    assert isinstance(result.stdout, str)
    assert result.stdout.strip().splitlines()[-1] == ("postgresql" if engine == "postgres" else "sqlite")


def test_status_and_reinit_on_postgres(pg_server, tmp_path):
    """status works against postgres, and a second init takes the 'verify existing' path."""
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname)

    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Init failed: {result.stderr}"
    assert "Initializing a new ArchiveBox" in result.stdout

    result = run_archivebox_cmd(["status"], cwd=tmp_path, env=env, timeout=120)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Status failed: {result.stderr}"
    assert f"postgresql://{PG_TEST_USER}@" in result.stdout, f"status should show the postgres DSN:\n{result.stdout}"

    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Re-init failed: {result.stderr}"
    assert "Verifying and updating existing ArchiveBox collection" in result.stdout

    result = run_archivebox_cmd(["manage", "migrate", "--noinput"], cwd=tmp_path, env=env, timeout=90)
    assert result.returncode == 0 and "No migrations to apply" in result.stdout, result.stderr


def test_add_list_remove_on_postgres(pg_server, tmp_path):
    """Real add/list/remove CLI flows store and retrieve rows from postgres."""
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, disable_extractors=True)
    test_url = "https://example.com/abx-postgres-test"

    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_cmd(["add", "--index-only", "--tag", "Research-Reports", test_url], cwd=tmp_path, env=env, timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Add failed: {result.stderr}\n{result.stdout}"
    run_queued_crawls(tmp_path, env)

    (snapshot_count,) = pg_query(pg_server, dbname, "SELECT COUNT(*) FROM core_snapshot")[0]
    assert snapshot_count >= 1, "Snapshot row not written to postgres"
    (crawl_count,) = pg_query(pg_server, dbname, "SELECT COUNT(*) FROM crawls_crawl")[0]
    assert crawl_count >= 1, "Crawl row not written to postgres"

    result = run_archivebox_cmd(["list"], cwd=tmp_path, env=env, timeout=120)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"List failed: {result.stderr}"
    assert "example.com/abx-postgres-test" in result.stdout, f"Added URL missing from list output:\n{result.stdout}"

    result = run_archivebox_cmd(["search", "abx-postgres-test"], cwd=tmp_path, env=env, timeout=120)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Search failed: {result.stderr}"
    assert "example.com/abx-postgres-test" in result.stdout, f"Added URL missing from search output:\n{result.stdout}"
    # The tag is a substring filter and independently proves the loose word
    # through its association. Also compile the sibling JSONB file predicate.
    result = run_archivebox_cmd(["search", "tags:research (reports OR filetype:pdf)"], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, result.stderr
    assert test_url in result.stdout

    result = run_archivebox_cmd(
        ["remove", "--yes", "--delete", "--filter-type=exact", test_url],
        cwd=tmp_path,
        env=env,
        timeout=120,
    )
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Remove failed: {result.stderr}\n{result.stdout}"
    (snapshot_count,) = pg_query(pg_server, dbname, f"SELECT COUNT(*) FROM core_snapshot WHERE url = '{test_url}'")[0]
    assert snapshot_count == 0, "Snapshot row should be deleted from postgres"


def test_tag_search_and_smart_folder_membership_on_postgres(pg_server, tmp_path):
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, disable_extractors=True, SNAPSHOTS_PER_PAGE="2")
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, f"Init failed: {result.stderr}\n{result.stdout}"
    assert pg_query(
        pg_server,
        dbname,
        """SELECT data_type FROM information_schema.columns
        WHERE table_schema = 'public' AND (table_name, column_name) IN
        (('core_tag', 'id'), ('core_snapshot_tags', 'tag_id')) ORDER BY table_name""",
    ) == [("integer",), ("integer",)]
    (version,) = pg_query(pg_server, dbname, "SHOW server_version")[0]

    script = """
from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import Exists, OuterRef
from django.test import Client

from archivebox.core.list_results_util import load_snapshot_list_results
from archivebox.core.models import ArchiveResult, Folder, Snapshot
from archivebox.core.smart_folders import RuleQuery
from archivebox.crawls.models import Crawl
from archivebox.search.interpreter import SnapshotSearch

assert connection.vendor == "postgresql"
admin = get_user_model().objects.create_superuser("pgtags", "pgtags@example.com", "unused-test-password")
base = "https://www.postgresql.org/docs/14/"
crawl = Crawl.objects.create(urls=base, created_by=admin)

def snapshot(page, tags=()):
    row = Snapshot.objects.create(url=base + page + ".html", crawl=crawl)
    if tags:
        row.save_tags(tags)
    return row

overlap = snapshot("queries", ["reference,notes archive", "research detail"])
exact = snapshot("sql-select", ["reference,notes", "reference,notes archive", "research"])
case_variant = snapshot("functions-matching", ["Reference,Notes uppercase", "Research upper"])
separate = snapshot("functions-string", ["reference", "notes", "research"])
untagged = snapshot("planner-optimizer")
other = snapshot("indexes", ["reference,notes", "research"])
scope = Snapshot.objects.filter(pk__in=[row.pk for row in (overlap, exact, case_variant, separate, untagged)])
query = 'tags:"reference,notes",research'
expected = {exact.pk, overlap.pk, case_variant.pk}
streamed = list(SnapshotSearch(scope, query, streaming=True).stream())
assert streamed[0] == exact.pk, streamed
assert len(streamed) == len(expected) and set(streamed) == expected, streamed
assert set(SnapshotSearch(scope, query).queryset().values_list("pk", flat=True)) == expected
assert list(SnapshotSearch(scope.order_by("created_at", "pk"), query, streaming=True).stream()) == [
    overlap.pk, exact.pk, case_variant.pk,
]
assert list(SnapshotSearch(scope, 'tags:"Reference,Notes",Research').stream()) == [case_variant.pk]
assert list(SnapshotSearch(scope, 'tags__name__exact:"reference,notes"').stream()) == [exact.pk]
assert set(SnapshotSearch(scope, f'~({query})').stream()) == {separate.pk, untagged.pk}
assert set(SnapshotSearch(scope, f'({query} AND ~tags:Research) OR url:planner-optimizer').stream()) == {
    exact.pk, overlap.pk, untagged.pk,
}

rule = {"field": "tags__name", "lookup": "icontains", "value": "REFERENCE,NOTES"}
folder = Folder.objects.create(name="Reference notes", rules=rule)
compiler = RuleQuery()
assert set(scope.filter(compiler.compile({**rule, "lookup": "not_contains"})).values_list("pk", flat=True)) == {
    separate.pk, untagged.pk,
}
assert list(scope.filter(compiler.compile({**rule, "lookup": "isnull"})).values_list("pk", flat=True)) == [untagged.pk]
expected_order = [other.pk, case_variant.pk, exact.pk, overlap.pk]
# The PostgreSQL page projection returns UUID text, while links use compact IDs.
saved = ArchiveResult.objects.create(
    snapshot=exact, plugin="screenshot", hook_name="on_Snapshot__50_screenshot",
    status=ArchiveResult.StatusChoices.SUCCEEDED, output_str="screenshot/screenshot.png",
    output_files={"screenshot.png": {"size": 42}}, output_size=42,
)
for query in (
    "archiveresult__screenshot__succeeded__output_size__gte:42",
    "archiveresult__screenshot__output_str__iregex:PNG$",
    "archiveresult__screenshot__output_files__has_key:screenshot.png",
):
    assert list(SnapshotSearch(scope, query, streaming=True).stream()) == [exact.pk]
    matches = scope.filter(compiler.compile({"query": query}))
    matches.query._candidate_row = True
    assert list(matches) == [exact]
for grid in (False, True):
    summaries = load_snapshot_list_results([exact, overlap], images_only=True, grid=grid)
    assert [(row.id, row.snapshot_id) for row in summaries[exact.pk].results] == [(saved.pk.hex, exact.pk.hex)]
    assert not summaries[overlap.pk].results
reference = Snapshot.objects.filter(
    Exists(Snapshot.objects.filter(pk=OuterRef("pk"), tags__name__icontains=rule["value"]))
).order_by("-created_at", "-pk")
assert list(reference.values_list("pk", flat=True)) == expected_order
assert list(Snapshot.objects.in_folder(folder.pk).values_list("pk", flat=True)) == expected_order
client = Client()
client.force_login(admin)
for page, offset in ((1, 0), (2, 2)):
    response = client.get("/admin/core/snapshot/", {"folder": folder.pk, "p": page}, HTTP_HOST="admin.archivebox.localhost:8000")
    assert response.status_code == 200, response.status_code
    rows = [row.pk for row in response.context_data["cl"].result_list]
    assert rows == expected_order[offset : offset + 2], rows
peer = Snapshot.objects.create(url=exact.url, crawl=Crawl.objects.create(urls=base, created_by=admin))
peer.save_tags(["research"])
duplicates = Folder.objects.create(name="Redundant Captures", rules={"query": "tags:research url_count__gt:1", "sort": "url"})
response = client.get("/admin/core/snapshot/", {"folder": duplicates.pk}, HTTP_HOST="admin.archivebox.localhost:8000")
assert response.status_code == 200 and {row.pk for row in response.context_data["cl"].result_list} == {exact.pk, peer.pk}
assert not scope.in_folder(duplicates.pk).exists()
print("TAG_FILTERS_VERIFIED")
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, f"Tag search failed on PostgreSQL {version}:\n{result.stderr}\n{result.stdout}"
    assert "TAG_FILTERS_VERIFIED" in result.stdout
    print(f"Verified tag membership and pagination on PostgreSQL {version}")


def test_postgres_filetype_pages(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname(), disable_extractors=True, SNAPSHOTS_PER_PAGE="1")
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, result.stderr
    script = """
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from archivebox.core.models import ArchiveResult, Folder, Snapshot
from archivebox.crawls.models import Crawl
from django_abx_search.pagination.paginators import queryset_page
from archivebox.search.interpreter import SnapshotSearch

owner = get_user_model().objects.create_superuser("listener", "", None)
crawl = Crawl.objects.create(urls="https://feeds.npr.org/510289/podcast.xml", created_by=owner)
scope = Snapshot.objects.order_by("-created_at", "-pk").values_list("pk", flat=True)
def saved(url, plugin, files):
    row = Snapshot.objects.create(crawl=crawl, url=url)
    ArchiveResult.objects.create(snapshot=row, plugin=plugin, output_files=files, status="succeeded")
    return row.pk

audio = {"size": 300000, "mimetype": "audio/mpeg"}
song = saved("https://open.spotify.com/track/5CQ30WqJwcep0pYcV4AMNc", "ytdlp", {"Podcast.mp3": audio})
episode = saved("https://open.spotify.com/episode/0t3NFoql3jFVlFW5iTWfIN", "ytdlp", {"stream": audio})
feed = saved(crawl.urls, "podcast_archiver", {"short.mp3": {"size": 12345}})
mix = saved("https://music.youtube.com/", "ytdlp", {"episode-9.m4a": audio, "song.flac": audio})
paper = saved("https://arxiv.org/abs/1706.03762", "staticfile", {"Paper.PDF": {"size": 150}})
video = saved("https://archive.org/details/BigBuckBunny_328", "responses", {"clip": {"mimetype": "video/mp4"}})
article = saved("https://www.w3.org/", "defuddle", {"content.html": {"size": 1234}, "content.txt": {"size": 500}})
saved("https://www.npr.org/", "pdf", {"print.pdf": {"size": 2345}})
Snapshot.objects.filter(pk__in=[song, episode]).update(permissions="public")
# Visibility comes from the folder itself, even when a saved search is empty.
Folder.objects.create(name="Unmatched", permissions="public", rules={"query": "domain:unmatched.archive.org"})
Folder.objects.create(name="Hidden music", permissions="private", rules={"query": "filetype:music"})
with CaptureQueriesContext(connection) as queries:
    visible = {folder.name for folder in Folder.tree(public=True)}
assert {"🎵 Music", "🎙️ Podcasts", "Unmatched"} <= visible
assert "Hidden music" not in visible
assert len(queries) == 1
sql = queries[0]["sql"]
assert '"core_folder"' in sql and not any(term in sql for term in ('"core_snapshot"', '"core_archiveresult"', "jsonb_each")), sql
for kind, expected in (("music", [mix, song]), ("podcast", [mix, feed, episode]), ("paper", [paper]), ("video", [video]), ("article", [article])):
    query = SnapshotSearch(scope, "filetype:" + kind).sql_queryset(ranked=True)
    # A sparse result must not repeat the manifest search for a succession
    # of overlapping speculative windows before reading the ordered page.
    with CaptureQueriesContext(connection) as queries:
        assert queryset_page(query, base_queryset=scope, start=0, size=51) == expected, kind
    assert len(queries) == 1, (kind, len(queries))
    # The same expression can arrive via a folder, where it is composed with
    # other predicates and the original search queryset no longer exists.
    from archivebox.core.smart_folders import RuleQuery
    stacked = scope.filter(RuleQuery().compile({"query": f"filetype:{kind} AND ~domain:example.org"})).order_by("created_at", "pk")
    with CaptureQueriesContext(connection) as queries:
        assert queryset_page(stacked, base_queryset=scope, start=0, size=51) == expected[::-1]
    assert len(queries) == 1, (kind, len(queries), "repeated the file search")
    assert queryset_page(query, base_queryset=scope, start=1, size=1) == expected[1:2]
    bounded = query.filter(pk__in=[paper, episode, song, video, article])
    bounded.query._candidate_row = True
    assert list(bounded) == [pk for pk in expected if pk not in (feed, mix)]

# A plugin OR alongside domains must probe only the current candidate.
# PostgreSQL can turn EXISTS into a full hash of every ArchiveResult.
plugins = "plugins:static OR plugins:responses OR domain:*.w3.org"
matches = scope.filter(RuleQuery().compile({"query": plugins}))
assert list(matches) == [article, video, paper]
assert list(matches[:1]) == [article]
assert "EXISTS" not in str(matches.query), matches.query
assert list(matches.filter(RuleQuery().compile({"query": "~plugins:static"}))) == [article, video]

client = Client(HTTP_HOST="admin.archivebox.localhost:8000")
client.force_login(owner)
url = "/admin/core/snapshot/"
params = {"viewer": "musiclist", "q": "filetype:music"}
first = client.get(url, params)
assert first.status_code == 200, first.status_code
assert [row.pk for row in first.context_data["cl"].result_list] == [mix]
assert b'data-pagination-pending' in first.content and b'rel="next"' in first.content
second = client.get(url, dict(params, p=2), headers={"X-ArchiveBox-Search-Rows": "0", "X-ArchiveBox-Search-Fragment": "rows"})
assert second.status_code == 200, second.status_code
assert b'data-snapshot-rows' in second.content and b'id="changelist-form"' not in second.content
assert [row.pk for row in second.context_data["cl"].result_list] == [song]
assert b'aria-current="page">2<' in second.content
music = Folder.objects.get(name="🎵 Music", parent__name="🗂️ Media Types")
shortcut = {"folder": str(music.pk), "folder_label": music.name}
# The cache key includes PostgreSQL's cumulative table counters. Publish
# this session's fixture writes before warming the cache, otherwise their
# delayed publication can change the key between two read-only requests.
with connection.cursor() as cursor:
    cursor.execute("SELECT pg_stat_force_next_flush()")
page = client.get(url, shortcut).context_data["cl"]
assert page.snapshot_view == "musiclist" and not page.query
assert [row.pk for row in page.result_list] == [mix]
assert page.snapshot_page_key
# A subsequent stats flush without any writes must leave the page reusable.
with connection.cursor() as cursor:
    cursor.execute("SELECT pg_stat_force_next_flush()")
again = client.get(url, shortcut).context_data["cl"]
assert again.snapshot_page_key == page.snapshot_page_key, (page.snapshot_page_key, again.snapshot_page_key)
assert again.snapshot_cached_rows is not None
more = client.get(url, dict(shortcut, p=2), headers={"X-ArchiveBox-Search-Rows": "0", "X-ArchiveBox-Search-Fragment": "rows"})
assert [row.pk for row in more.context_data["cl"].result_list] == [song]
assert b'id="changelist-form"' not in more.content and b'data-total="2"' in more.content
with CaptureQueriesContext(connection) as queries:
    scoped = client.get(url, dict(shortcut, domain="open.spotify.com"))
assert scoped.status_code == 200
assert not any("COUNT(" in q["sql"].upper() and "jsonb_each" in q["sql"] for q in queries)
footer = client.get(url, shortcut, headers={"X-ArchiveBox-Search-Fragment": "pagination"})
assert b'data-total="2"' in footer.content and b'id="changelist-form"' not in footer.content
music.rules = {"viewer": "musiclist", "query": "domain:open.spotify.com"}
music.save()
filtered = client.get(url, shortcut).context_data["cl"]
assert filtered.snapshot_page_key is None
assert [row.pk for row in filtered.result_list] == [song]
Snapshot.objects.filter(pk=mix).update(title="New playlist title", modified_at=timezone.now())
assert b"New playlist title" in client.get(url, params).content
searched = client.get(url, dict(params, q="filetype:music domain:open.spotify.com"))
assert [row.pk for row in searched.context_data["cl"].result_list] == [song]
assert searched.context_data["cl"].snapshot_page_key is None
print("FILETYPE_PAGES_VERIFIED")
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, f"{result.stderr}\n{result.stdout}"
    assert "FILETYPE_PAGES_VERIFIED" in result.stdout


def test_live_progress_counts_open_downloads_on_postgres(pg_server, tmp_path):
    """The live progress view's grouped open-result counts run on postgres and
    count a queued download only while its snapshot and crawl can still run."""
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, disable_extractors=True)
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, f"Init failed: {result.stderr}"
    result = run_archivebox_cmd(["add", "--index-only", "https://example.com/abx-postgres-progress"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, f"Add failed: {result.stderr}\n{result.stdout}"
    run_queued_crawls(tmp_path, env)

    script = """
import json
from django.contrib.auth import get_user_model
from django.test import Client
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl

snapshot = Snapshot.objects.get(url="https://example.com/abx-postgres-progress")
Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.STARTED)
Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.STARTED)
ArchiveResult.objects.create(snapshot=snapshot, plugin="singlefile", hook_name="on_Snapshot__50_singlefile", status=ArchiveResult.StatusChoices.QUEUED)
admin = get_user_model().objects.create_superuser("pgprogress", "pgprogress@example.com", "unused-test-password")
client = Client()
client.force_login(admin)

def counts():
    response = client.get("/progress.json", HTTP_HOST="admin.archivebox.localhost:8000")
    assert response.status_code == 200, response.content[:500]
    payload = response.json()
    return {key: payload[key] for key in ("archiveresults_queued", "downloads_queued")}

running = counts()
Crawl.objects.filter(pk=snapshot.crawl_id).update(status=Crawl.StatusChoices.SEALED)
Snapshot.objects.filter(pk=snapshot.pk).update(status=Snapshot.StatusChoices.SEALED)
print("PROGRESS_COUNTS=" + json.dumps({"running": running, "sealed": counts()}))
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, f"Live progress on postgres failed: {result.stderr}\n{result.stdout}"
    line = next(line for line in result.stdout.splitlines() if line.startswith("PROGRESS_COUNTS="))
    counts = json.loads(line.removeprefix("PROGRESS_COUNTS="))
    assert counts == {
        "running": {"archiveresults_queued": 1, "downloads_queued": 1},
        "sealed": {"archiveresults_queued": 1, "downloads_queued": 0},
    }


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_nodes_share_login_and_leave_remote_processes_running(request, tmp_path, engine):
    dbname = unique_dbname()
    nodes = []
    for name in ("lime", "lemon"):
        data = tmp_path / name
        data.mkdir()
        if engine == "postgres":
            env = pg_cli_env(request.getfixturevalue("pg_server"), dbname, ARCHIVEBOX_MACHINE_ID=name)
        else:
            env = cli_env(
                ARCHIVEBOX_DATABASE_ENGINE="sqlite",
                ARCHIVEBOX_MACHINE_ID=name,
                ARCHIVEBOX_DATABASE_NAME=str(tmp_path / "shared.sqlite3"),
            )
        result = run_archivebox_cmd(["init", "--quick"], cwd=data, env=env, timeout=300)
        assert result.returncode == 0, result.stderr
        nodes.append((data, env))

    if engine == "sqlite":
        assert (tmp_path / "migrate.lock").is_file()
        assert not any((data / "index.sqlite3").exists() for data, _ in nodes)
        result = run_archivebox_cmd(["status"], cwd=data, env=env, check=True)
        assert "shared.sqlite3" in result.stdout

    login = """
from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import Client
from archivebox.machine.models import Process
admin = get_user_model().objects.create_superuser('operator', password='test-login')
client = Client()
assert client.login(username=admin.username, password='test-login')
print(settings.SESSION_COOKIE_NAME, client.cookies[settings.SESSION_COOKIE_NAME].value, settings.CSRF_COOKIE_NAME, Process.current().machine_id)
"""
    data, env = nodes[0]
    result = run_archivebox_cmd(["manage", "shell", "-c", login], cwd=data, env=env)
    assert result.returncode == 0, result.stderr
    session, value, csrf, machine = result.stdout.strip().splitlines()[-1].split()
    check = f"""
from django.conf import settings
from django.test import Client
from archivebox.machine.models import Machine, Process
assert settings.SESSION_COOKIE_NAME == {session!r}
assert settings.CSRF_COOKIE_NAME == {csrf!r}
client = Client()
client.cookies[{session!r}] = {value!r}
response = client.get('/admin/', HTTP_HOST='admin.archivebox.localhost:8000')
assert response.wsgi_request.user.username == 'operator'
assert str(Machine.current().pk) != {machine!r}
from archivebox.config.constants import CONSTANTS
before = CONSTANTS.CONFIG_FILE.read_bytes()
lime = Machine.objects.get(pk={machine!r})
lime.config['TIMEOUT'] = 137
lime.save(update_fields=['config', 'modified_at'], strict_config_mirror=True)
assert CONSTANTS.CONFIG_FILE.read_bytes() == before
remote = Process.objects.create(machine_id={machine!r}, process_type='hook', status='running')
Process.cleanup_stale_running()
Process.cleanup_orphaned_workers()
remote.refresh_from_db()
assert remote.is_running
"""
    data, env = nodes[1]
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=data, env=env)
    assert result.returncode == 0, result.stderr
    data, env = nodes[0]
    result = run_archivebox_cmd(["config", "--get", "TIMEOUT"], cwd=data, env=env)
    assert result.returncode == 0 and "137" in result.stdout, result.stderr
    assert "TIMEOUT = 137" in (data / "ArchiveBox.conf").read_text()


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_site_read_only_during_migration_and_version_drift(request, tmp_path, engine):
    if engine == "postgres":
        env = pg_cli_env(request.getfixturevalue("pg_server"), unique_dbname())
    else:
        env = cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_DATABASE_NAME=str(tmp_path / "shared.sqlite3"))
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True, timeout=300)
    check = """
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client
from archivebox.api.models import APIToken
from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.misc.checks import migration_notice
from archivebox.misc.db import apply_migrations, migration_lock

# An up-to-date init must not briefly make every other worker read-only.
from django.test.utils import CaptureQueriesContext
from pathlib import Path
lock = Path(settings.DATABASES["default"]["NAME"]).with_name("migrate.lock")
if connection.vendor == "sqlite":
    before = lock.stat().st_mtime_ns
with CaptureQueriesContext(connection) as queries:
    assert apply_migrations() == []
assert not any("pg_advisory_lock(" in q["sql"] for q in queries)
if connection.vendor == "sqlite":
    assert lock.stat().st_mtime_ns == before

browser = Client(enforce_csrf_checks=True, HTTP_HOST='admin.archivebox.localhost:8000')
def submit(path, **fields):
    return browser.post(path, {**fields, 'csrfmiddlewaretoken': browser.cookies[settings.CSRF_COOKIE_NAME].value})

with migration_lock():
    form = browser.get('/admin/login/')
    assert b'first-admin-form' in form.content, form.status_code
    setup = submit('/admin/login/', username='bootstrap', password1='First-Admin-Test-123!', password2='First-Admin-Test-123!')
    assert setup.status_code == 503 and not get_user_model().objects.filter(username='bootstrap').exists()

admin = get_user_model().objects.create_superuser('operator', password='test-login')
client = Client(HTTP_HOST='admin.archivebox.localhost:8000')
assert client.login(username=admin.username, password='test-login')
admin.refresh_from_db()
assert admin.last_login is not None
def create():
    return client.post('/api/v1/core/tags/create/', {'name': 'migration-test'}, content_type='application/json')

message = 'Some actions disabled during maintenance.'
def read_only(instruction):
    sessions = Session.objects.count()
    admin.refresh_from_db()
    last_login = admin.last_login
    assert browser.get('/admin/login/').status_code == 200
    logged_in = submit('/admin/login/', username=admin.username, password='test-login', next='/admin/core/snapshot/')
    assert logged_in.status_code == 302 and logged_in.url == '/admin/core/snapshot/', logged_in.status_code
    # The redirect may hit a different worker with its own cached readiness.
    redirected = peer.get(logged_in.url)
    assert redirected.status_code == 200 and redirected.wsgi_request.user.pk == admin.pk, redirected.status_code
    page = browser.get(logged_in.url)
    assert page.wsgi_request.user.pk == admin.pk and instruction.encode() in page.content
    admin.refresh_from_db()
    assert admin.last_login == last_login and Session.objects.count() == sessions
    assert submit('/add/', url='https://www.djangoproject.com/').status_code == 503
    assert submit('/api/v1/auth/get_api_token').status_code == 503
    assert submit('/admin/logout/').status_code in (200, 302)
    assert not browser.get('/admin/login/').wsgi_request.user.is_authenticated
    response = create()
    assert response.status_code == 503, (response.status_code, response.content[:300])
    assert response.json()['detail'] == '[READ-ONLY] ' + message
    assert response['Retry-After']
    blocked = client.post('/add/')
    assert blocked.status_code == 503 and blocked.content.decode() == '[READ-ONLY] ' + message
    assert client.get('/web/https://news.ycombinator.com/').status_code == 503
    assert not Snapshot.objects.exists() and not Crawl.objects.exists()
    assert client.get('/health/').content == b'OK'
    page = client.get('/admin/core/snapshot/')
    assert page.status_code == 200, (page.status_code, page.get('Location'))
    assert b'archivebox-system-warning-banner' in page.content and b'READ-ONLY' in page.content
    assert b'id="archivebox-system-warning-banner" role="status"' in page.content
    assert page.content.index(b'id="header"') < page.content.index(b'id="archivebox-migrations"') < page.content.index(b'id="progress-monitor"')
    assert message.encode() in page.content
    assert instruction.encode() in page.content
    if instruction == 'DB is migrating':
        assert b'Site is updating' in page.content and b'migration-progress.js' in page.content
        assert b'Refresh after migration' not in page.content
        # This node has never observed any snapshot directories.
        assert b'Snapshot layouts last observed' not in page.content
        assert 'Disk —' not in page.content.decode()
        assert b'No snapshots in DB' not in page.content and b'Target v' not in page.content
        assert b'Filesystem migration' not in page.content and b'FS pending' not in page.content
        assert b'on this server' in page.content and b'0:00:' in page.content, page.content[:400]
    public = Client().get('/admin/login/').content
    assert instruction.encode() not in public and message.encode() in public
    assert b'data-eta=' not in public and b'data-eta=' not in page.content
    assert not Tag.objects.filter(name='migration-test').exists()
    assert not APIToken.objects.filter(created_by=admin).exists()

peer = Client(HTTP_HOST='admin.archivebox.localhost:8000')
peer.cookies = browser.cookies
assert peer.get('/ready/').status_code == 200
# Cache the same endpoints as the admin page without minting an API token
# before we test that login leaves the collection untouched.
assert migration_notice(admin=True)['layouts'] == 'No snapshots in DB'
with migration_lock():
    read_only("DB is migrating")
# Keep serving from the same worker after the migrating process exits.
with migration_lock():
    call_command('migrate', 'crawls', '0020_crawl_folder', interactive=False, verbosity=0)
read_only("archivebox init")
apply_migrations()
recorder = MigrationRecorder(connection)
recorder.record_applied('core', '9999_next_release')
read_only("Upgrade this server")
try:
    apply_migrations()
except RuntimeError as error:
    assert 'core.9999_next_release' in str(error)
else:
    raise AssertionError('An older init accepted a schema upgraded while it waited')
assert browser.get('/admin/login/').status_code == 200
assert submit('/admin/login/', username=admin.username, password='test-login').status_code == 302
assert browser.get('/admin/').wsgi_request.user.pk == admin.pk
with migration_lock():
    recorder.record_unapplied('core', '9999_next_release')
assert browser.get('/ready/').status_code == 200
assert browser.get('/admin/').status_code == 302
assert not browser.get('/admin/login/').wsgi_request.user.is_authenticated
assert submit('/admin/login/', username=admin.username, password='test-login').status_code == 302
assert browser.session['_auth_user_id'] == str(admin.pk)
response = create()
assert response.status_code == 200, (response.status_code, response.content[:300])
assert Tag.objects.filter(name='migration-test').exists()
page = client.get('/admin/core/snapshot/')
assert page.status_code == 200 and message.encode() not in page.content and b'READ-ONLY' not in page.content
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
@pytest.mark.parametrize("nodes", range(1, 6))
def test_migration_restart_with_live_writers(request, tmp_path, engine, nodes):
    """Keep each node's Django connections alive across a killed migrator and a rolling upgrade."""
    import signal

    env = (
        pg_cli_env(request.getfixturevalue("pg_server"), unique_dbname())
        if engine == "postgres"
        else cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_DATABASE_NAME=str(tmp_path / "shared.sqlite3"))
    )
    peers = []
    for i in range(nodes):
        # Same-host containers can share all of /data or just the SQLite volume.
        root = tmp_path / ("shared" if engine == "sqlite" and nodes <= 3 else f"node{i}")
        root.mkdir(exist_ok=True)
        config = {**env, "ARCHIVEBOX_MACHINE_ID": f"node{i}"}
        run_archivebox_cmd(["init", "--quick"], cwd=root, env=config, check=True, timeout=300)
        peers.append((root, config))

    probe = """
import os, sys
from django.db import DatabaseError, transaction
from django.test import Client
from archivebox.core.models import Tag
from archivebox.misc.db import sqlite_immediate_transaction_mode
client = Client()
print('ready', flush=True)
for line in sys.stdin:
    label = os.environ['ARCHIVEBOX_MACHINE_ID'] + '-' + line.strip()
    for mode in ('single', 'batch', 'atomic'):
        name = label + mode
        try:
            if mode == 'single':
                Tag.objects.create(name=name)
            elif mode == 'batch':
                with transaction.atomic():
                    Tag.objects.bulk_create([Tag(name=name, created_by_id=None)])
            else:
                # Tag.save reads webhook subscriptions before inserting.
                with sqlite_immediate_transaction_mode('default'), transaction.atomic():
                    Tag.objects.create(name=name)
        except DatabaseError:
            assert not Tag.objects.filter(name=name).exists()
            assert line.strip() in ('locked', 'behind')
        else:
            assert line.strip() in ('before', 'after') and Tag.objects.filter(name=name).exists()
    assert client.get('/health/').status_code == 200
    print(client.get('/ready/').status_code, flush=True)
"""

    def start(peer, code):
        root, config = peer
        return run_archivebox_cmd(["manage", "shell", "-c", code], cwd=root, env=config, wait=False, stdin=subprocess.PIPE)

    def ready(proc):
        assert any(line.strip() == "ready" for line in proc.stdout), proc.stderr.read()

    writers = []

    def phase(name, status):
        for proc in writers:
            proc.stdin.write(name + "\n")
            proc.stdin.flush()
        for proc in writers:
            result = proc.stdout.readline().strip()
            assert result == str(status), result or proc.stderr.read()

    owner = None
    upgrading = []
    try:
        for peer in peers:
            writers.append(start(peer, probe))
        for proc in writers:
            ready(proc)
        phase("before", 200)
        owner = start(
            peers[-1],
            """
import sys
from archivebox.misc.db import migration_lock
from django.core.management import call_command
from django.db import connection, transaction
with migration_lock():
    print('ready', flush=True)
    sys.stdin.readline()
    call_command('migrate', 'crawls', '0019', interactive=False, verbosity=0)
    # Kill the owner with real DDL and migration records still uncommitted.
    with connection.constraint_checks_disabled(), transaction.atomic():
        call_command('migrate', 'crawls', '0020_crawl_folder', interactive=False, verbosity=0)
        print('ready', flush=True)
        sys.stdin.readline()
""",
        )
        ready(owner)
        phase("locked", 503)
        blocked = run_archivebox_cmd(["add", "--bg", "https://www.postgresql.org/docs/"], cwd=peers[0][0], env=peers[0][1], timeout=15)
        assert blocked.returncode == 3 and "read-only" in blocked.stderr and "Traceback" not in blocked.stderr, blocked.stderr
        # This worker misses the entire schema change while suspended.
        writers[0].send_signal(signal.SIGSTOP)
        require(owner.stdin).write("migrate\n")
        require(owner.stdin).flush()
        ready(owner)
        owner.send_signal(signal.SIGKILL)
        assert owner.wait(timeout=15) == -signal.SIGKILL
        writers[0].send_signal(signal.SIGCONT)
        phase("behind", 503)
        # The remaining processes race to upgrade the same shared database.
        upgrading = [run_archivebox_cmd(["init", "--quick"], cwd=root, env=config, wait=False) for root, config in peers]
        output = []
        for proc in upgrading:
            stdout, stderr = proc.communicate(timeout=90)
            assert proc.returncode == 0, (stdout, stderr)
            output.append(stdout + stderr)
        for migration in ("crawls.0020_crawl_folder", "crawls.0021_crawl_display_names"):
            assert sum(migration in text for text in output) == 1, output
        phase("after", 200)
    finally:
        for proc in [*writers, owner, *upgrading]:
            if proc and proc.poll() is None:
                proc.send_signal(signal.SIGCONT)
                if proc.stdin:
                    proc.stdin.close()
                else:
                    proc.terminate()
                proc.wait(timeout=15)


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_shared_crawl_uses_capturing_machine_concurrency(request, tmp_path, engine):
    dbname = unique_dbname()
    nodes = []
    for machine, slots in (("lime", 4), ("cabbage", 2)):
        data = tmp_path / machine
        data.mkdir()
        if engine == "postgres":
            env = pg_cli_env(request.getfixturevalue("pg_server"), dbname, ARCHIVEBOX_MACHINE_ID=machine)
        else:
            env = cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_MACHINE_ID=machine)
            if nodes:
                (data / "index.sqlite3").symlink_to(nodes[0][0] / "index.sqlite3")
        run_archivebox_cmd(["init", "--quick"], cwd=data, env=env, check=True, timeout=300)
        run_archivebox_cmd(["config", "--set", f"CRAWL_MAX_CONCURRENT_SNAPSHOTS={slots}"], cwd=data, env=env, check=True)
        env["CHROME_ARGS_EXTRA"] = '["--use-angle=vulkan"]' if machine == "lime" else '["--disable-features=Translate"]'
        nodes.append((data, env))

    data, env = nodes[0]
    # An explicit override equal to the submitting node's default still
    # differs from the capturing node's default.
    run_archivebox_cmd(["add", "--bg", "https://www.postgresql.org/docs/current/"], cwd=data, env=env, check=True)
    run_archivebox_cmd(
        ["add", "--bg", "--crawl-max-concurrent-snapshots=4", "https://docs.djangoproject.com/"],
        cwd=data,
        env=env,
        check=True,
    )
    check = """
from archivebox.config.common import get_config
from archivebox.crawls.models import Crawl
default, explicit = Crawl.objects.order_by("created_at")
assert "CHROME_ARGS_EXTRA" not in default.config
assert get_config(crawl=default).CHROME_ARGS_EXTRA == get_config().CHROME_ARGS_EXTRA
from archivebox.config.common import build_crawl_config_snapshot
assert build_crawl_config_snapshot(overrides={"CHROME_ARGS_EXTRA": ["--use-angle=vulkan"]})["CHROME_ARGS_EXTRA"] == ["--use-angle=vulkan"]
assert "CRAWL_MAX_CONCURRENT_SNAPSHOTS" not in default.config
assert explicit.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 4
assert get_config(crawl=default).CRAWL_MAX_CONCURRENT_SNAPSHOTS == get_config().CRAWL_MAX_CONCURRENT_SNAPSHOTS
assert get_config(crawl=explicit).CRAWL_MAX_CONCURRENT_SNAPSHOTS == 4
"""
    for (data, env), slots in zip(nodes, (4, 2), strict=True):
        script = check + f"assert get_config().CRAWL_MAX_CONCURRENT_SNAPSHOTS == {slots}"
        script += """
import os
os.environ["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] = "3"
assert get_config(crawl=default).CRAWL_MAX_CONCURRENT_SNAPSHOTS == 3
assert get_config(crawl=explicit).CRAWL_MAX_CONCURRENT_SNAPSHOTS == 3
explicit.refresh_from_db()
assert explicit.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] == 4
del os.environ["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]
assert get_config(crawl=explicit).CRAWL_MAX_CONCURRENT_SNAPSHOTS == 4
"""
        result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=data, env=env)
        assert result.returncode == 0, result.stderr

    # A remote settings edit reaches the DB before this node can mirror it
    # into ArchiveBox.conf. Existing jobs must see the new machine value too.
    data, env = nodes[1]
    change = """
from archivebox.machine.models import Machine
machine = Machine.objects.exclude(pk=Machine.current().pk).get()
machine.config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"] = 0
machine.save(update_fields=["config", "modified_at"], strict_config_mirror=True)
"""
    run_archivebox_cmd(["manage", "shell", "-c", change], cwd=nodes[0][0], env=nodes[0][1], check=True)
    result = run_archivebox_cmd(
        ["manage", "shell", "-c", check + "assert get_config().CRAWL_MAX_CONCURRENT_SNAPSHOTS == 0"],
        cwd=data,
        env=env,
    )
    assert result.returncode == 0, result.stderr

    # The add page submits its displayed default even when left untouched.
    data, env = nodes[0]
    submit = """
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from archivebox.crawls.models import CrawlSchedule
client = Client()
client.force_login(get_user_model().objects.create_superuser("submitter"))
for slots in ("4", "0"):
    response = client.post(reverse("add"), {
        "url": f"https://news.ycombinator.com/newest?p={slots}",
        "depth": "0", "max_urls": "0", "crawl_max_size": "0", "snapshot_max_size": "0",
        "schedule": "daily", "persona": "Default", "permissions": "public",
        "crawl_max_concurrent_snapshots": slots,
    }, HTTP_HOST="admin.archivebox.localhost:5797")
    assert response.status_code == 302, response.status_code
    schedule = CrawlSchedule.objects.latest("created_at")
    expected = None if slots == "4" else 0
    assert schedule.template.config.get("CRAWL_MAX_CONCURRENT_SNAPSHOTS") == expected
    assert schedule.config.get("CRAWL_MAX_CONCURRENT_SNAPSHOTS") == expected
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", submit], cwd=data, env=env)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("engine", ["postgres", "sqlite"])
def test_runner_skips_owned_crawl_and_recovers_after_exit(pg_server, tmp_path, engine):
    dbname = unique_dbname()
    if engine == "postgres":
        env = pg_cli_env(pg_server, dbname, disable_extractors=True, ARCHIVEBOX_MACHINE_ID="lime")
        other = tmp_path / "peer"
        other.mkdir()
    else:
        env = cli_env(disable_extractors=True, ARCHIVEBOX_MACHINE_ID="lime")
        other = tmp_path
    peer = {**env, "ARCHIVEBOX_MACHINE_ID": "lemon"}

    def snapshot_states():
        query = "SELECT status FROM core_snapshot ORDER BY created_at"
        if engine == "postgres":
            return pg_query(pg_server, dbname, query)
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(tmp_path / "index.sqlite3")) as db:
            return db.execute(query).fetchall()

    for data, config in ((tmp_path, env), (other, peer)):
        result = run_archivebox_cmd(["init", "--quick", "--force"], cwd=data, env=config, timeout=300)
        assert result.returncode == 0, result.stderr

    # Keep a real lifecycle open while another node runs its startup recovery
    # and queue selection, including a due sibling ahead of the other crawl.
    owner = r"""
from archivebox.crawls.models import Crawl
from archivebox.core.models import Snapshot
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.machine.models import Process
from django.utils import timezone
from datetime import timedelta
import sys
Process.current()
other = Crawl.objects.create(urls='https://www.postgresql.org/docs/current/')
Snapshot.objects.create(crawl=other, url=other.urls)
first = Crawl.objects.create(urls='https://www.djangoproject.com/\nhttps://docs.djangoproject.com/', status='started', config={'CRAWL_MAX_CONCURRENT_SNAPSHOTS': 1})
with crawl_lifecycle_lock(str(first.id)):
    Snapshot.objects.create(crawl=first, url=first.urls.splitlines()[0], status='started', retry_at=timezone.now()+timedelta(minutes=1))
    Snapshot.objects.create(crawl=first, url=first.urls.splitlines()[1])
    print('OWNED', flush=True)
    sys.stdin.readline()
    # The next runner will have both a backlog and an interrupted capture.
    backlog = Crawl.objects.create(urls='https://www.postgresql.org/docs/17/')
    Snapshot.objects.create(crawl=backlog, url=backlog.urls)
first.refresh_from_db()
assert first.status == Crawl.StatusChoices.QUEUED, first.status
"""
    running = run_archivebox_cmd(["manage", "shell", "-c", owner], cwd=tmp_path, env=env, wait=False, stdin=subprocess.PIPE)
    try:
        assert any(line.strip() == "OWNED" for line in require(running.stdout)), require(running.stderr).read()
        contender = """
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.crawls.models import Crawl
from archivebox.core.recovery_util import recover_orchestrator_state
from uuid import UUID
recover_orchestrator_state()
key = Crawl.objects.get(status='started').pk
with crawl_lifecycle_lock(str(UUID(hex=key.hex)), blocking=False) as claimed:
    assert not claimed
"""
        # An ad hoc CLI can lack the service's machine ID. It still shares
        # the collection and must respect the active runner's claim.
        for config in (peer, {**peer, "ARCHIVEBOX_MACHINE_ID": ""}):
            result = run_archivebox_cmd(["manage", "shell", "-c", contender], cwd=other, env=config)
            assert result.returncode == 0, result.stderr
        result = run_archivebox_cmd(["run", "--no-stdin"], cwd=other, env=peer, timeout=90)
        assert result.returncode == 0, result.stderr
        assert snapshot_states() == [
            ("sealed",),
            ("started",),
            ("queued",),
        ]
    finally:
        running.communicate(input="done\n", timeout=15)
    assert running.returncode == 0, running.stderr
    result = run_archivebox_cmd(["run", "--no-stdin"], cwd=other, env=peer, timeout=90)
    assert result.returncode == 0, result.stderr
    assert snapshot_states() == [("sealed",)] * 4
    if engine == "postgres":
        assert pg_query(pg_server, dbname, "SELECT url FROM core_snapshot ORDER BY downloaded_at") == [
            ("https://www.postgresql.org/docs/current/",),
            ("https://www.djangoproject.com/",),
            ("https://docs.djangoproject.com/",),
            ("https://www.postgresql.org/docs/17/",),
        ]

    # Sealed crawls can still have a live filesystem operation. A peer must
    # not confuse that operation with a cancelled runner reservation.
    maintenance = """
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.crawls.models import Crawl
import sys
with crawl_lifecycle_lock(str(Crawl.objects.order_by("pk").first().pk)) as claimed:
    assert claimed
    print("MAINTENANCE", flush=True)
    sys.stdin.readline()
"""
    running = run_archivebox_cmd(
        ["manage", "shell", "-c", maintenance],
        cwd=tmp_path,
        env={**env, "ARCHIVEBOX_MACHINE_ID": ""},
        wait=False,
        stdin=subprocess.PIPE,
    )
    try:
        assert any(line.strip() == "MAINTENANCE" for line in require(running.stdout)), require(running.stderr).read()
        check = contender.replace("get(status='started')", "order_by('pk').first()")
        run_archivebox_cmd(["manage", "shell", "-c", check], cwd=other, env=peer, check=True)
    finally:
        running.communicate(input="done\n", timeout=15)
    assert running.returncode == 0, running.stderr

    # A local takeover replaces a PID. Even after the first process exits,
    # a peer must leave the resumed crawl for its original machine.
    paused = """
from archivebox.config import CONSTANTS
from archivebox.core.takeover_util import runner_gate
from archivebox.crawls.locks import crawl_lifecycle_lock
from archivebox.crawls.models import Crawl
from archivebox.core.models import Snapshot
from archivebox.machine.models import Process
runner = Process.current()
assert runner_gate().enter_single_runner_gate(runner)
crawl = Crawl.objects.create(urls='https://www.postgresql.org/docs/17/sql-select.html', status='started')
with crawl_lifecycle_lock(str(crawl.pk)) as claimed:
    assert claimed
    Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    assert crawl.pause()
runner.mark_exited()
assert crawl.resume()
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", paused], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    result = run_archivebox_cmd(["run", "--no-stdin"], cwd=other, env=peer, timeout=90)
    assert result.returncode == 0, result.stderr
    assert snapshot_states() == [("sealed",)] * 4 + [("queued",)]
    result = run_archivebox_cmd(["run", "--no-stdin"], cwd=tmp_path, env=env, timeout=90)
    assert result.returncode == 0, result.stderr
    assert snapshot_states() == [("sealed",)] * 5


def disconnect_clients(pg_server, dbname):
    # A short-lived client can close between the activity scan and the
    # signal. Require a real disconnect and verify every original PID is gone,
    # including clients PostgreSQL reported as already exiting.
    dropped = pg_query(
        pg_server,
        dbname,
        "SELECT pid, pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
        "WHERE datname=current_database() AND backend_type='client backend' AND pid<>pg_backend_pid()",
    )
    assert any(signaled for _, signaled in dropped), dropped
    remaining = pg_query(pg_server, dbname, "SELECT pid FROM pg_stat_activity WHERE datname=current_database()")
    assert {pid for pid, _ in dropped}.isdisjoint(pid for (pid,) in remaining), (dropped, remaining)


def test_postgres_server_keeps_serving_after_disconnect(pg_server, tmp_path, free_tcp_port_factory):
    import time
    from .conftest import get_http_response, start_archivebox_server, stop_archivebox_process

    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, live=True, wget=True, ARCHIVEDOTORG_ENABLED="False")
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    port = free_tcp_port_factory()
    server = start_archivebox_server(tmp_path, port=port, env=env, log_name="foreground.log")
    try:
        disconnect_clients(pg_server, dbname)
        # Cross multiple ownership polls. Losing the parent's session must
        # not stop HTTP or the queue worker it already started.
        for _ in range(3):
            time.sleep(1)
            assert server.poll() is None, server.log_path.read_text()
            assert get_http_response(port, host=f"127.0.0.1:{port}", path="/health/").status_code == 200
        run_archivebox_cmd(["add", "--bg", "--plugins=wget", "https://www.postgresql.org/about/"], cwd=tmp_path, env=env, check=True)
        deadline = time.monotonic() + 90
        while pg_query(pg_server, dbname, "SELECT status FROM core_snapshot") != [("sealed",)]:
            assert server.poll() is None and time.monotonic() < deadline, server.log_path.read_text()
            time.sleep(0.2)
        assert pg_query(pg_server, dbname, "SELECT status FROM core_archiveresult WHERE plugin='wget'") == [("succeeded",)]
    finally:
        stop_archivebox_process(server)


def test_postgres_crawl_id_reconnects_after_disconnect(pg_server, tmp_path):
    import time

    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, ARCHIVEDOTORG_ENABLED="False")
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    run_archivebox_cmd(["add", "--bg", "--plugins=wget,hashes", "https://www.postgresql.org/"], cwd=tmp_path, env=env, check=True)
    [(crawl_id,)] = pg_query(pg_server, dbname, "SELECT id FROM crawls_crawl")
    log = tmp_path / "run.log"
    with log.open("w") as output:
        runner = run_archivebox_cmd(
            ["run", f"--crawl-id={crawl_id}"],
            cwd=tmp_path,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            wait=False,
        )
    try:
        deadline = time.monotonic() + 60
        while not pg_query(pg_server, dbname, "SELECT id FROM core_snapshot WHERE status='started'"):
            assert runner.poll() is None and time.monotonic() < deadline, log.read_text()
            time.sleep(0.05)
        # A primary switch drops all sessions at once. Let the command
        # reacquire its own crawl and finish through normal queue selection.
        disconnect_clients(pg_server, dbname)
        assert runner.wait(timeout=120) == 0, log.read_text()
        assert pg_query(pg_server, dbname, "SELECT status FROM core_snapshot") == [("sealed",)]
        assert pg_query(pg_server, dbname, "SELECT status FROM core_archiveresult WHERE plugin='hashes'") == [("succeeded",)]
    finally:
        if runner.poll() is None:
            runner.terminate()
            runner.wait(timeout=15)


def test_postgres_daemon_reconnects_after_disconnect(pg_server, tmp_path):
    import time
    import psycopg

    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, disable_extractors=True)
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    log = tmp_path / "daemon.log"
    with log.open("w") as output:
        runner = run_archivebox_cmd(["run", "--daemon"], cwd=tmp_path, env=env, stdout=output, stderr=subprocess.STDOUT, wait=False)
    try:
        for count, url in enumerate(("https://www.postgresql.org/", "https://www.djangoproject.com/"), start=1):
            with psycopg.connect(**pg_server, dbname=dbname, autocommit=True) as listener:
                listener.execute("LISTEN archivebox_crawl_queued")
                run_archivebox_cmd(["add", "--bg", url], cwd=tmp_path, env=env, check=True)
                assert next(listener.notifies(timeout=1, stop_after=1), None) is not None
            deadline = time.monotonic() + 30
            while pg_query(pg_server, dbname, "SELECT count(*) FROM crawls_crawl WHERE status='sealed'") != [(count,)]:
                assert runner.poll() is None and time.monotonic() < deadline, log.read_text()
                time.sleep(0.1)
            if count == 1:
                # Drop the daemon's scheduler and async ORM connections in this
                # disposable database. The same PID must handle the next add.
                disconnect_clients(pg_server, dbname)
        assert pg_query(pg_server, dbname, "SELECT status FROM core_snapshot") == [("sealed",), ("sealed",)]
    finally:
        runner.terminate()
        runner.wait(timeout=15)


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_schedule_rechecks_due_time_after_other_node_dispatches(request, tmp_path, engine):
    env = pg_cli_env(request.getfixturevalue("pg_server"), unique_dbname()) if engine == "postgres" else cli_env()
    env.pop("ARCHIVEBOX_MACHINE_ID", None)
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, result.stderr
    script = """
from archivebox.crawls.models import Crawl, CrawlSchedule
from datetime import timedelta
from django.utils import timezone
template = Crawl.objects.create(urls='https://www.python.org/', created_at=timezone.now()-timedelta(days=2))
schedule = CrawlSchedule.objects.create(template=template, schedule='24h')
peer = CrawlSchedule.objects.get(pk=schedule.pk)
now = timezone.now()
assert schedule.is_due(now) and peer.is_due(now)
schedule.dispatch_if_due(now)
peer.dispatch_if_due(now)
assert schedule.crawl_set.exclude(pk=template.pk).count() == 1
from archivebox.misc.db import uses_crawl_claims
assert not uses_crawl_claims()
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", script], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr


def test_sqlite_remains_the_default(tmp_path):
    """Without DATABASE_ENGINE config, init keeps using the sqlite file backend."""
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=cli_env(), timeout=300)
    assert isinstance(result.stdout, str)
    assert result.returncode == 0, f"Init failed: {result.stderr}"
    assert (tmp_path / "index.sqlite3").exists(), "sqlite file should be created by default"


def test_capture_limit_verification_on_postgres(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname())
    setup = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=120)
    assert setup.returncode == 0, setup.stderr + setup.stdout
    result = run_archivebox_cmd(
        [
            "manage",
            "shell",
            "-c",
            """
from django.contrib.auth import get_user_model
from django.utils import timezone
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.crawls.models import Crawl
user = get_user_model().objects.create_user(username='caps-control')
crawl = Crawl.objects.create(urls='https://capture.invalid/db', created_by=user, config={'CRAWL_MAX_SIZE':100,'CRAWL_TIMEOUT':0})
sealed = Snapshot.objects.create(url='https://capture.invalid/stored',crawl=crawl, status='sealed', retry_at=None, output_size=10)
running = Snapshot.objects.create(url=crawl.urls,crawl=crawl, status='started', retry_at=timezone.now())
for n in range(2):
    ArchiveResult.objects.create(snapshot=running, plugin='screenshot', hook_name=str(n), status='succeeded',output_files={'same.png':{'size':80}},output_size=80)
assert crawl._crawl_output_size_from_results() == 90
assert crawl.limit_stop_reason(verify_output_size=True) == ''
ArchiveResult.objects.create(snapshot=running, plugin='screenshot', hook_name='third',status='succeeded',output_files={'different.png':{'size':30}},output_size=30)
assert crawl._crawl_output_size_from_results() == 120
assert crawl.limit_stop_reason(verify_output_size=True) == 'crawl_max_size'
print('CAP_SQL_POSTGRES_OK')
""",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=45,
    )
    assert "CAP_SQL_POSTGRES_OK" in result.stdout


def test_migrate_process_env_on_postgres(pg_server, tmp_path):
    dbname = unique_dbname()
    env = pg_cli_env(pg_server, dbname, disable_extractors=True)
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True)
    create = """
from archivebox.machine.models import Machine, Process
machine = Machine.current()
for i in range(4):
    Process.objects.create(machine=machine, process_type="hook", status="exited", env={"TITLE_ENABLED": "True", "TIMEOUT": i})
"""
    run_archivebox_cmd(["manage", "shell", "-c", create], cwd=tmp_path, env=env, check=True)
    for expected in (4, 0):
        result = run_archivebox_cmd(["update", "--migrate-only"], cwd=tmp_path, env=env, check=True)
        assert isinstance(result.stdout, str)
        assert f"Migrated {expected} process environments." in result.stdout
        assert pg_query(
            pg_server,
            dbname,
            """
            SELECT c.config, p.env FROM machine_process p JOIN machine_configset c ON c.id=p.config_set_id
            WHERE p.process_type='hook' ORDER BY p.env->>'TIMEOUT'
        """,
        ) == [({"TITLE_ENABLED": "True"}, {"TIMEOUT": i}) for i in range(4)]

    verify = """
from archivebox.machine.models import Process
hooks = list(Process.objects.filter(process_type="hook", env__icontains="TITLE_ENABLED"))
assert len(hooks) == 4
assert all(process.env["TITLE_ENABLED"] == "True" for process in hooks)
hooks[0].env["TITLE_ENABLED"] = "False"
hooks[0].save(update_fields=["env"])
assert Process.objects.filter(process_type="hook", env__icontains="True").count() == 3
assert Process.objects.get(process_type="hook", env__icontains="False").pk == hooks[0].pk
"""
    run_archivebox_cmd(["manage", "shell", "-c", verify], cwd=tmp_path, env=env, check=True)


def test_storage_worker_publishes_the_whole_capture_on_seal(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname())
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True, timeout=300)
    common = f"""
from archivebox.core.models import Snapshot
from archivebox.storage.backends import archive_storage
from django.conf import settings
from django.test import override_settings
from pathlib import Path
bucket = Path({str(tmp_path / "bucket")!r})
backend = dict(BACKEND="django.core.files.storage.FileSystemStorage", OPTIONS=dict(location=bucket))
override_settings(ARCHIVE_STORAGE_UPLOAD=True, STORAGES=dict(settings.STORAGES, archive_remote=backend)).enable()
"""
    worker = run_archivebox_cmd(
        ["manage", "shell", "-c", common + "\nfrom archivebox.storage.workers import run; run()"],
        cwd=tmp_path,
        env=env,
        wait=False,
    )
    try:
        publication = (
            common
            + """
import time
from django.db import connection
from archivebox import tests
from archivebox.crawls.models import Crawl
from archivebox.storage.workers import upload_claim, upload_capture, active_upload, checkpoint_path, read_checkpoint
from archivebox.config.common import get_config
from archivebox.workers.supervisord_util import build_server_worker_plan
def storage_commands():
    workers, logs, components = build_server_worker_plan(config=get_config(), host="127.0.0.1", port=8000, debug=False, reload=False, nothreading=False)
    assert components.count("storage") == 1
    return [worker["command"] for worker, _ in workers if "archivebox.storage.workers" in worker["command"]]
commands = storage_commands()
assert len(commands) == 2
assert sum("--catalog" in cmd for cmd in commands) == 1
with override_settings(ARCHIVE_STORAGE_UPLOAD=False):
    assert storage_commands() == commands
storage = archive_storage()
# Wait for the actual listener rather than racing its process startup.
deadline = time.monotonic() + 15
with connection.cursor() as cur:
    while True:
        cur.execute("SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND query='LISTEN archivebox_snapshot_sealed'")
        if cur.fetchone():
            break
        assert time.monotonic() < deadline, 'No seal listener'
        time.sleep(0.05)
crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
first = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="sealed", retry_at=None)
second = Snapshot.objects.create(crawl=crawl, url="https://www.postgresql.org/about/", status="started")
fixtures = Path(tests.__file__).parent / "fixtures"
image = (fixtures / "redirected-image/image.png").read_bytes()
jpeg = (fixtures / "bablosoft-lazy-image/pic.jpg").read_bytes()
root = second.output_dir
dest = bucket / root.relative_to(storage.location)
previews = (
    "screenshot/screenshot.png",
    "screenshot/screenshot.jpg",
    "favicon/favicon.ico",
    "screenshot/screenshot-1.png",
    "chrome_extension_screenshot/screenshot-1.png",
    "chrome_extension_screenshot/screenshot.png",
    "chrome_extension_screenshot/screenshot.jpg",
    "chrome_extension_viewport/screenshot.jpg",
)
other = ("screenshot/screenshot-2.png", "chrome_extension_screenshot/screenshot-2.png", "responses/image.png")
paths = {name: jpeg if name.endswith(".jpg") else image for name in previews + other}
for name in paths:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_bytes(paths[name])
second.write_index_jsonl()
with upload_claim(first):
    assert second.seal()
    deadline = time.monotonic() + 10
    while not (dest / "index.jsonl").is_file() or active_upload(f"core.snapshot:{second.pk}"):
        assert time.monotonic() < deadline, "Sealed capture was not published"
        time.sleep(0.05)
    assert active_upload(f"core.snapshot:{first.pk}")
    assert all((dest / name).read_bytes() == paths[name] for name in paths)
    assert (dest / "index.jsonl").read_bytes() == (root / "index.jsonl").read_bytes()
assert set(paths) <= set(read_checkpoint(checkpoint_path(storage, second)))
"""
        )
        result = run_archivebox_cmd(["manage", "shell", "-c", publication], cwd=tmp_path, env=env)
        assert result.returncode == 0, result.stderr
    finally:
        worker.terminate()
        worker.communicate(timeout=15)


def test_storage_listener_drains_pending_seals(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname())
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True, timeout=300)
    probe = """
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.misc.db import listen_for_snapshot_seals
from django.test import override_settings

crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
with override_settings(ARCHIVE_STORAGE_UPLOAD=True), listen_for_snapshot_seals() as wait:
    # A slow upload can span many commits. Exceed one libpq receive buffer
    # even on a Unix socket, where notifications are coalesced more than on TLS.
    ids = set()
    for i in range(350):
        snapshot = Snapshot.objects.create(crawl=crawl, url=f"{crawl.urls}?page={i}", status="started")
        ids.add(snapshot.pk)
        assert snapshot.seal()
    received = wait(0)
    assert received == ids, f"Got {len(received)} of {len(ids)} pending seals"
    assert not wait(0)
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", probe], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr


def test_storage_worker_sees_seal_older_than_its_scan(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname())
    run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, check=True, timeout=300)
    common = f"""
from archivebox.crawls.models import Crawl
from archivebox.core.models import Snapshot
from django.conf import settings
from django.test import override_settings
from pathlib import Path
bucket = Path({str(tmp_path / "bucket")!r})
backend = dict(BACKEND="django.core.files.storage.FileSystemStorage", OPTIONS=dict(location=bucket))
override_settings(ARCHIVE_STORAGE_UPLOAD=True, STORAGES=dict(settings.STORAGES, archive_remote=backend)).enable()
"""
    # Start storage after both previews exist. Only one has sealed. Its
    # remote publication proves the scan has passed the other's index time.
    prepare = (
        common
        + """
from archivebox import tests
image = (Path(tests.__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
for url in (crawl.urls, "https://www.postgresql.org/about/"):
    snapshot = Snapshot.objects.create(crawl=crawl, url=url, status="started")
    path = snapshot.output_dir / "screenshot/screenshot.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image)
    snapshot.write_index_jsonl()
assert snapshot.seal()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", prepare], cwd=tmp_path, env=env, check=True)
    worker = run_archivebox_cmd(
        ["manage", "shell", "-c", common + "\nfrom archivebox.storage.workers import run; run()"],
        cwd=tmp_path,
        env=env,
        wait=False,
    )
    try:
        publication = (
            common
            + """
import time
from django.db import transaction
from archivebox.storage.backends import archive_storage
from archivebox.storage.workers import active_upload
storage = archive_storage()
def published(snapshot):
    path = snapshot.output_dir / "screenshot/screenshot.png"
    target = bucket / path.relative_to(storage.location)
    deadline = time.monotonic() + 12
    while not target.is_file() or active_upload(f"core.snapshot:{snapshot.pk}"):
        assert time.monotonic() < deadline, "Storage missed the seal after its scan watermark"
        time.sleep(0.05)
    assert target.read_bytes() == path.read_bytes()
published(Snapshot.objects.get(status="sealed"))
second = Snapshot.objects.get(status="started")
published_at = second.modified_at
with transaction.atomic():
    assert second.seal(modified_at=published_at)
    assert second.modified_at == published_at
    assert not (bucket / second.output_dir.relative_to(storage.location) / "screenshot/screenshot.png").exists()
published(second)
"""
        )
        result = run_archivebox_cmd(["manage", "shell", "-c", publication], cwd=tmp_path, env=env)
        assert result.returncode == 0, result.stderr
    finally:
        worker.terminate()
        worker.communicate(timeout=15)


def _storage_nodes(request, tmp_path, engine):
    dbname = unique_dbname()
    nodes = []
    for machine in ("cabbage", "lime", "lemon", "retired"):
        data = tmp_path / machine
        data.mkdir()
        if engine == "postgres":
            env = pg_cli_env(request.getfixturevalue("pg_server"), dbname, ARCHIVEBOX_MACHINE_ID=machine)
        else:
            # Three processes on one host share a local SQLite database but
            # keep separate archive roots, like the PostgreSQL workers.
            env = cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite", ARCHIVEBOX_MACHINE_ID=machine)
            if nodes:
                (data / "index.sqlite3").symlink_to(nodes[0][0] / "index.sqlite3")
        result = run_archivebox_cmd(["init", "--quick"], cwd=data, env=env, timeout=300)
        assert result.returncode == 0, result.stderr
        if machine == "retired":
            # This machine initialized the collection but never ran storage.
            run_archivebox_cmd(
                ["manage", "shell", "-c", "from archivebox.machine.models import Machine; Machine.current()"],
                cwd=data,
                env=env,
                check=True,
            )
        else:
            nodes.append((data, env))

    # Each node has its own writable local archive. Only the database and the
    # remote destination are shared. Keep one uploader active while a peer
    # tries the same snapshot, then publish from the third node.
    common = f"""
from archivebox.crawls.models import Crawl
from archivebox.core.models import Snapshot
from archivebox.storage.models import File
from archivebox.storage.workers import UploadBusy, upload, upload_claim
from django.conf import settings
from django.test import override_settings
from django.db import connection
from pathlib import Path
assert connection.vendor == {"postgresql" if engine == "postgres" else "sqlite"!r}
bucket = Path({str(tmp_path / "bucket")!r})
backend = dict(BACKEND="django.core.files.storage.FileSystemStorage", OPTIONS=dict(location=bucket))
override_settings(ARCHIVE_STORAGE_UPLOAD=True, STORAGES=dict(settings.STORAGES, archive_remote=backend)).enable()
from archivebox.storage.cleanup import register_storage_worker
register_storage_worker()
"""
    # All three storage workers have started before the first deletion.
    for data, env in nodes:
        run_archivebox_cmd(["manage", "shell", "-c", common], cwd=data, env=env, check=True)
    return nodes, common


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_web_only_filesystem_background_jobs(request, tmp_path, engine):
    nodes, common = _storage_nodes(request, tmp_path, engine)
    web, worker = nodes[:2]
    common += """
from archivebox.workers.filesystem_background_jobs import TRANSFER_WORKER_TYPE, enqueue_crawl_owner_transfer, job_queue
from archivebox.machine.models import Process
from django.contrib.auth import get_user_model
Process.current()
"""
    submit = (
        common
        + """
with override_settings(ARCHIVE_STORAGE_UPLOAD=False):
    crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/", status="sealed")
    owner = get_user_model().objects.create_user(username="archivebox")
    job = enqueue_crawl_owner_transfer(crawl, owner.pk)
    assert job_queue.pending().get().pk == job.pk
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", submit], cwd=web[0], env=web[1], check=True)
    dispatch = (
        common
        + """
assert not Process.objects.filesystem_background_jobs([TRANSFER_WORKER_TYPE]).exists()
assert job_queue.pending().get().worker_type == TRANSFER_WORKER_TYPE
with override_settings(STORAGES={"default": settings.STORAGES["default"]}):
    assert not job_queue.pending().exists()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", dispatch], cwd=worker[0], env=worker[1], check=True)


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
@pytest.mark.parametrize("resume", [False, True])
def test_storage_progress_across_workers(request, tmp_path, engine, resume):
    # Block an actual remote comparison across a heartbeat. The web server
    # shares only the database. The first file must finish before the
    # worker can report it, and the bar must disappear on completion.
    nodes, common = _storage_nodes(request, tmp_path, engine)
    data, env = nodes[1]
    page = (
        common
        + """
import os
from django.utils import timezone
from archivebox.storage.workers import reconcile, scan_captures, upload_capture
from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE
from archivebox.storage.backends import archive_storage
storage = archive_storage()
crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
# A local, already published snapshot appears in the same scan as the two
# uploads. A restarted worker can also encounter it first in a recovered job.
# Neither discovery nor a successful checkpoint hit is upload work.
unchanged = Snapshot.objects.create(crawl=crawl, url="https://www.postgresql.org/support/", status="started", downloaded_at=timezone.now())
unchanged.output_dir.mkdir(parents=True)
unchanged.write_index_jsonl()
assert unchanged.seal()
assert upload_capture(unchanged, storage)
if RESUME:
    list(scan_captures([unchanged], worker_type=UPLOAD_WORKER_TYPE))
for index, url in enumerate((crawl.urls, "https://www.postgresql.org/about/")):
    snapshot = Snapshot.objects.create(crawl=crawl, url=url, status="started", downloaded_at=timezone.now())
    path = snapshot.output_dir / "title/title.txt"
    path.parent.mkdir(parents=True)
    path.write_text(url)
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    if index:
        remote = bucket / path.relative_to(storage.location)
        remote.parent.mkdir(parents=True)
        os.mkfifo(remote)
        print("UPLOADING " + str(remote), flush=True)
    # Only these two captures require work, even across separate pages.
    if RESUME:
        list(scan_captures([snapshot], worker_type=UPLOAD_WORKER_TYPE))
reconcile(storage, {})
assert File.objects.filter(snapshot=snapshot, path__endswith="/title/title.txt").exists()
"""
    )
    running = run_archivebox_cmd(["manage", "shell", "-c", f"RESUME = {resume!r}\n" + page], cwd=data, env=env, wait=False)
    assert running.stdout is not None and running.stderr is not None
    remote = next((line.strip().split(" ", 1)[1] for line in running.stdout if line.startswith("UPLOADING ")), None)
    assert remote, running.stderr.read()
    try:
        data, env = nodes[0]
        monitor = (
            common
            + """
import time
from archivebox.workers.filesystem_background_jobs import job_queue
from archivebox.workers.filesystem_background_jobs import UPLOAD_WORKER_TYPE
from archivebox.storage.workers import queued_captures
from archivebox.machine.models import Process
with override_settings(ARCHIVE_STORAGE_UPLOAD=False):
    deadline = time.monotonic() + 22
    while True:
        rows = job_queue.rows(live=True)
        if rows:
            break
        assert time.monotonic() < deadline, rows
        time.sleep(0.2)
    row, = rows
    assert row["unit"] == "captures", row
    assert row["label"] == "Uploading captures" and row["done"] == 1 and row["total"] == 2 and not row["queued"], row
    assert row["indeterminate"], row
    # Monitoring may read a peer's counter. A worker must opt in
    # explicitly to see any other machine's queue.
    assert not Process.objects.filesystem_background_jobs(["storage-upload"]).filter(status="queued").exists()
    worker = Process.objects.filesystem_background_jobs(["storage-upload"], all_machines=True).get(status="queued")
    assert row["detail"] == worker.machine.hostname + " · www.postgresql.org", row
    assert not list(queued_captures([], worker_type=UPLOAD_WORKER_TYPE))
"""
        )
        result = run_archivebox_cmd(["manage", "shell", "-c", monitor], cwd=data, env=env)
        assert result.returncode == 0, result.stderr
    finally:
        if running.poll() is None:
            Path(remote).write_bytes(b"https://www.postgresql.org/about/")
        running.communicate(timeout=15)
    assert running.returncode == 0, running.stderr
    completed = (
        common
        + """
from archivebox.workers.filesystem_background_jobs import job_queue
assert not job_queue.rows(live=True)
assert File.objects.filter(path__endswith="/title/title.txt").count() == 2
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", completed], cwd=data, env=env, check=True)


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_storage_workers_share_upload_claims(request, tmp_path, engine):
    nodes, common = _storage_nodes(request, tmp_path, engine)
    owner = (
        common
        + """
import sys
crawl = Crawl.objects.create(urls="https://www.postgresql.org/docs/current/")
snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, status="started")
assert snapshot.seal()
with upload_claim(snapshot):
    assert not connection.in_atomic_block
    print("OWNED", flush=True)
    sys.stdin.readline()
"""
    )
    data, env = nodes[0]
    running = run_archivebox_cmd(["manage", "shell", "-c", owner], cwd=data, env=env, wait=False, stdin=subprocess.PIPE)
    write = (
        common
        + """
snapshot = Snapshot.objects.get()
path = snapshot.output_dir / "title/title.txt"
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(snapshot.url)
snapshot.write_index_jsonl()
"""
    )
    try:
        assert running.stdout is not None and running.stderr is not None
        assert any(line.strip() == "OWNED" for line in running.stdout), running.stderr.read()
        data, env = nodes[1]
        contender = (
            write
            + """
try:
    upload("snapshot", snapshot.pk)
except UploadBusy:
    assert not File.objects.filter(snapshot=snapshot).exists()
    assert not bucket.exists()
    from archivebox.storage.backends import UploadPending, archive_storage
    storage = archive_storage()
    key = path.relative_to(storage.location).as_posix()
    # Even during a competing publication this node's own bytes are usable.
    with storage.open(key) as local:
        assert local.read().decode() == snapshot.url
    # A crawl upload must keep going when a peer owns just one snapshot.
    sibling = Snapshot.objects.create(crawl=snapshot.crawl, url="https://www.postgresql.org/about/", status="started")
    other = sibling.output_dir / "title/title.txt"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text(sibling.url)
    sibling.write_index_jsonl()
    assert sibling.seal() and snapshot.crawl.seal()
    upload("crawl", snapshot.crawl_id)
    assert not (bucket / key).exists()
    assert (bucket / other.relative_to(storage.location)).read_text() == sibling.url
    sibling.delete()
    path.unlink()
    try:
        storage.open(key)
    except UploadPending:
        assert not connection.in_atomic_block
    else:
        raise AssertionError("A pending upload was treated as a permanent miss")
else:
    raise AssertionError("A second worker acquired the active upload")
"""
        )
        result = run_archivebox_cmd(["manage", "shell", "-c", contender], cwd=data, env=env)
        assert result.returncode == 0, result.stderr
    finally:
        running.communicate(input="done\n", timeout=15)
    assert running.returncode == 0, running.stderr
    publish = (
        write
        + """
upload("snapshot", snapshot.pk)
entry = File.objects.get(snapshot=snapshot, path__endswith="/title/title.txt")
assert (bucket / entry.path.name).read_text() == snapshot.url
"""
    )
    # Each replica must catch up even if the name has been reused while
    # it was offline. Exercise the same startup order as the sync threads.
    replicate = """
from archivebox.personas.models import Persona
from archivebox.storage.inputs import publish_persona, sync_personas
p = Persona.get_or_create_named("Research")
if not p.config.get("_ARCHIVE_STORAGE_PERSONA"):
    p.ensure_dirs()
    (p.path / "cookies.txt").write_text("# Netscape HTTP Cookie File")
    publish_persona(p)
sync_personas()
assert (p.path / "cookies.txt").read_text() == "# Netscape HTTP Cookie File"
"""
    for data, env in reversed(nodes[1:]):
        result = run_archivebox_cmd(["manage", "shell", "-c", publish + replicate], cwd=data, env=env)
        assert result.returncode == 0, result.stderr

    cold = (
        common
        + """
from archivebox.storage.backends import archive_storage
entry = File.objects.get(path__endswith="/title/title.txt")
assert not Path(entry.path.path).exists()
with archive_storage().open(entry.path.name) as remote:
    assert remote.read().decode() == Snapshot.objects.get().url
"""
    )
    data, env = nodes[0]
    result = run_archivebox_cmd(["manage", "shell", "-c", cold + replicate], cwd=data, env=env)
    assert result.returncode == 0, result.stderr

    # A cold snapshot and a previous upload both leave local copies. Stop both
    # processes before Lime deletes the snapshot, then start fresh workers
    # after even the remote cleanup job has been removed.
    restore = (
        common
        + """
from archivebox.storage.backends import archive_storage
entry = File.objects.get(path__endswith="/title/title.txt")
assert archive_storage().restore(entry.path.name).read_text() == Snapshot.objects.get().url
print(entry.path.name)
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", restore], cwd=data, env=env)
    assert result.returncode == 0, result.stderr
    assert isinstance(result.stdout, str)
    name = result.stdout.strip().splitlines()[-1]
    remove = (
        common
        + """
from archivebox.machine.models import Process
from archivebox.storage.backends import archive_storage
from archivebox.storage.cleanup import drain_deletions
Snapshot.objects.get().delete()
from archivebox.personas.models import Persona
Persona.objects.get(name="Research").delete()
assert not Path("personas/Research").exists()
Persona.objects.create(name="Research")
assert Process.objects.filter(worker_type="persona-delete-local", status="queued").count() == 2
drain_deletions(archive_storage())
assert not list(bucket.rglob("cookies.txt"))
jobs = Process.objects.filter(worker_type="storage-delete")
assert jobs.exists() and not jobs.exclude(status="exited").exists()
jobs.delete()
# The two deleted snapshots each have one job per offline peer, even
# when a peer never downloaded the sibling.
assert Process.objects.filter(worker_type="storage-delete-local", status="queued").count() == 4
"""
    )
    data, env = nodes[1]
    result = run_archivebox_cmd(["manage", "shell", "-c", remove], cwd=data, env=env)
    assert result.returncode == 0, result.stderr
    bucket = tmp_path / "bucket"
    assert not (bucket / name).exists()
    restart = (
        common
        + """
from archivebox.storage.backends import archive_storage
from archivebox.machine.models import Process
from archivebox.storage.cleanup import drain_deletions
from archivebox.storage.workers import reconcile
from archivebox.storage.inputs import sync_personas
sync_personas()
drain_deletions(archive_storage())
assert not Path("personas/Research/cookies.txt").exists()
assert not list(bucket.rglob("cookies.txt"))
reconcile(archive_storage(), {})
print(Process.objects.filter(worker_type="storage-delete-local", status="queued").count())
assert not Snapshot.objects.exists()
"""
    )
    for remaining, (data, env) in zip((2, 0), (nodes[0], nodes[2]), strict=True):
        # Local caches are disposable. Only the shared queue knows what to delete.
        cache = data / "cache" / "storage"
        if cache.exists():
            shutil.rmtree(cache)
        local = data / "archive" / name
        assert local.is_file()
        local.touch()
        result = run_archivebox_cmd(["manage", "shell", "-c", restart], cwd=data, env=env)
        assert result.returncode == 0, result.stderr
        assert isinstance(result.stdout, str)
        assert int(result.stdout.strip().splitlines()[-1]) == remaining
        assert not local.parent.parent.exists()
        assert not (bucket / name).exists()

    # Restore on the last peer after completion, even at exactly the same path.
    data, env = nodes[2]
    local = data / "archive" / name
    local.parent.mkdir(parents=True)
    local.write_text("https://www.postgresql.org/docs/current/")
    result = run_archivebox_cmd(["manage", "shell", "-c", restart], cwd=data, env=env)
    assert result.returncode == 0, result.stderr
    assert local.read_text() == "https://www.postgresql.org/docs/current/"
    assert not (bucket / name).exists()

    # Rewrite a same-size file on Lime while the two other workers are offline.
    # Old copies are usable until the next worker pass, with no remote stat
    # or extra database work on local reads.
    create = """
snapshot = Snapshot.objects.create(crawl=Crawl.objects.get(), url="https://www.postgresql.org/about/", status="started")
assert snapshot.seal()
"""
    run_archivebox_cmd(
        ["manage", "shell", "-c", common + create + publish.removeprefix(common)],
        cwd=nodes[1][0],
        env=nodes[1][1],
        check=True,
    )
    for data, env in (nodes[0], nodes[2]):
        run_archivebox_cmd(["manage", "shell", "-c", restore], cwd=data, env=env, check=True)
    rerun = (
        common
        + """
from archivebox.core.models import ArchiveResult
from archivebox.storage.workers import prepare_rerun
from django.utils import timezone
import subprocess, sys
snapshot = Snapshot.objects.get()
entry = File.objects.get(path__endswith="/title/title.txt")
prepare_rerun(snapshot)
started = timezone.now()
path = Path(entry.path.path)
# Like a plugin, write in a child process. An immediate in-process rewrite
# can receive a filesystem ctime earlier than the hook's start timestamp.
subprocess.run([sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2])",
    str(path), snapshot.url.upper()], check=True)
assert started.timestamp() <= path.stat().st_ctime_ns / 1e9, (started, path.stat().st_ctime_ns)
ArchiveResult.objects.create(snapshot=snapshot, plugin="title", status="succeeded", start_ts=started,
    end_ts=timezone.now(), output_files={"title.txt": {"size": path.stat().st_size}})
upload("snapshot", snapshot.pk)
assert (bucket / entry.path.name).read_text() == snapshot.url.upper()
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", rerun], cwd=nodes[1][0], env=nodes[1][1])
    assert result.returncode == 0, result.stderr
    refresh = (
        common
        + """
from archivebox.storage.backends import archive_storage
from archivebox.storage.cleanup import drain_deletions
entry = File.objects.get(path__endswith="/title/title.txt")
path = Path(entry.path.path)
assert path.read_text() == Snapshot.objects.get().url
drain_deletions(archive_storage())
assert not path.exists()
assert archive_storage().restore(entry.path.name).read_text() == Snapshot.objects.get().url.upper()
"""
    )
    for data, env in (nodes[0], nodes[2]):
        run_archivebox_cmd(["manage", "shell", "-c", refresh], cwd=data, env=env, check=True)

    # An interrupted worker kept the first attempt's manifest and preview.
    # Let it see the peer's seal before the peer gets its first upload claim.
    capture = (
        common
        + """
from archivebox.core.models import ArchiveResult
from archivebox.machine.models import Machine, Process
from archivebox.storage.backends import archive_storage
from archivebox.storage.workers import checkpoint_path, read_checkpoint, reconcile, upload_capture
storage = archive_storage()
snapshot, _ = Snapshot.objects.get_or_create(crawl=Crawl.objects.get(), url="https://www.postgresql.org/support/", defaults={"status": "started"})
preview = snapshot.output_dir / "screenshot/screenshot.png"
index = snapshot.output_dir / "index.jsonl"
remote = bucket / snapshot.output_dir.relative_to(storage.location)
"""
    )
    attempt = (
        capture
        + """
from archivebox.services.process_service import ProcessService
from archivebox.services import create_bus
service = ProcessService(create_bus(name="crawl_config"))
service.record_crawl_config(Machine.current(), None, snapshot.crawl)
config_id, _ = service.split_env({"PATH": "/bin"})
"""
    )
    abandoned = (
        attempt
        + """
preview.parent.mkdir(parents=True)
preview.write_bytes(b"first attempt")
# A plugin disabled before takeover can retain its old result. That
# doesn't make this host the producer of the new screenshot or index.
hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited", config_set_id=config_id)
ArchiveResult.objects.create(snapshot=snapshot, plugin="pdf", process=hook, status="succeeded",
    output_files={"output.pdf": {"size": 9}})
snapshot.write_index_jsonl()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", abandoned], cwd=nodes[0][0], env=nodes[0][1], check=True)
    finish = (
        attempt
        + """
from django.utils import timezone
preview.parent.mkdir(parents=True)
preview.write_bytes(b"second attempt")
hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited", config_set_id=config_id)
ArchiveResult.objects.create(snapshot=snapshot, plugin="screenshot", process=hook, status="succeeded",
    start_ts=timezone.now(), end_ts=timezone.now(), output_files={"screenshot.png": {"size": preview.stat().st_size}})
assert snapshot.seal()
snapshot.write_index_jsonl()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", finish], cwd=nodes[2][0], env=nodes[2][1], check=True)
    stale = (
        capture
        + """
from django.test.utils import CaptureQueriesContext
before = index.read_bytes()
Process.current()
# A cached preview on the wrong node must not block the producer's
# first publication or notify waiting readers of a nonexistent upload.
with CaptureQueriesContext(connection) as queries:
    upload_capture(snapshot, storage, automatic=True)
    assert not remote.exists(), "abandoned screenshot was published"
assert not remote.exists(), "abandoned index was published"
updates = sum(q["sql"].startswith('UPDATE "machine_process"') and "STORAGE_UPLOAD" in q["sql"] for q in queries)
assert updates == 0, f"peer wrote upload state {updates} times"
assert not any("pg_notify" in q["sql"] for q in queries), "peer announced an upload"
retry = set()
reconcile(storage, {}, retry=retry)
assert not remote.exists(), "abandoned index was published"
assert not File.objects.filter(snapshot=snapshot).exists()
assert not checkpoint_path(storage, snapshot).exists()
assert (Snapshot, snapshot.pk) not in retry
assert preview.read_bytes() == b"first attempt" and index.read_bytes() == before
# Manual storage uploads must obey the same ownership rules as seal
# notifications. Neither can let an abandoned folder win the first PUT.
upload("snapshot", snapshot.pk)
assert not remote.exists(), "manual upload published an abandoned capture"
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", stale], cwd=nodes[0][0], env=nodes[0][1])
    assert result.returncode == 0, result.stderr
    winner = (
        capture
        + """
upload_capture(snapshot, storage, automatic=True)
assert (remote / "screenshot/screenshot.png").read_bytes() == b"second attempt"
reconcile(storage, {})
assert (remote / "index.jsonl").read_bytes() == index.read_bytes()
# After losing a checkpoint only the winning machine can replace an
# earlier upload. A later unrelated seal must not repeat the full scan.
published = remote / "screenshot/screenshot.png"
published.write_bytes(b"first attempt")
checkpoint_path(storage, snapshot).unlink()
retry = set()
since = reconcile(storage, {}, retry=retry)
assert (Snapshot, snapshot.pk) not in retry
assert preview.read_bytes() == published.read_bytes() == b"second attempt"
assert "screenshot/screenshot.png" in read_checkpoint(checkpoint_path(storage, snapshot))
checkpoint_path(storage, snapshot).unlink()
published.unlink()
reconcile(storage, {}, since=since, retry=retry)
assert not published.exists()
reconcile(storage, {}, retry=retry)
assert published.read_bytes() == b"second attempt"
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", winner], cwd=nodes[2][0], env=nodes[2][1], check=True)

    # The machine with the index can still have stale copies of another
    # process's outputs. Its scan happens first, before the producer uploads.
    retained = (
        capture
        + """
stale = snapshot.output_dir / "pdf/output.pdf"
stale.parent.mkdir()
stale.write_bytes(b"%PDF-1.4\\n")
stale.with_name("current.pdf").symlink_to("output.pdf")
reconcile(storage, {})
assert not (remote / "pdf/output.pdf").exists()
assert not (remote / "pdf/current.pdf").is_symlink()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", retained], cwd=nodes[2][0], env=nodes[2][1], check=True)

    # A late result from another worker needs neither a second seal nor
    # a local copy of the original machine's manifest.
    late_result = (
        capture
        + """
assert not index.exists()
late = snapshot.output_dir / "title/title.txt"
late.parent.mkdir(parents=True)
late.write_text(snapshot.url)
hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited")
ArchiveResult.objects.create(snapshot=snapshot, plugin="title", process=hook, status="succeeded",
    output_files={"title.txt": {"size": late.stat().st_size}})
reconcile(storage, {})
assert (remote / "title/title.txt").read_text() == snapshot.url
assert (remote / "screenshot/screenshot.png").read_bytes() == b"second attempt"
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", late_result], cwd=nodes[1][0], env=nodes[1][1], check=True)

    # The late writer does not make the interrupted node a producer.
    recheck = (
        capture
        + """
retry = set()
reconcile(storage, {}, retry=retry)
assert (Snapshot, snapshot.pk) not in retry, "abandoned copy was retried"
assert not checkpoint_path(storage, snapshot).exists()
assert preview.read_bytes() == b"first attempt"
assert (remote / "screenshot/screenshot.png").read_bytes() == b"second attempt"
# Its own file can still arrive after the new owner has published, even
# while the abandoned preview and partial index are present on this disk.
pdf = snapshot.output_dir / "pdf/output.pdf"
pdf.parent.mkdir(exist_ok=True)
pdf.write_bytes(b"%PDF-1.7\\n")
pdf.with_name("current.pdf").symlink_to("output.pdf")
late = snapshot.output_dir / "dom/output.html"
late.parent.mkdir()
late.write_text(snapshot.url)
hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited")
ArchiveResult.objects.create(snapshot=snapshot, plugin="dom", process=hook, status="succeeded",
    output_files={"output.html": {"size": late.stat().st_size}})
reconcile(storage, {}, retry=retry)
assert (remote / "dom/output.html").read_text() == snapshot.url
assert (remote / "pdf/output.pdf").read_bytes() == pdf.read_bytes()
assert (remote / "pdf/current.pdf").is_symlink()
assert (remote / "pdf/current.pdf").read_bytes() == pdf.read_bytes()
assert (remote / "screenshot/screenshot.png").read_bytes() == b"second attempt"
assert (remote / "index.jsonl").read_bytes() != index.read_bytes()
assert (Snapshot, snapshot.pk) not in retry
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", recheck], cwd=nodes[0][0], env=nodes[0][1])
    assert result.returncode == 0, result.stderr

    # Interrupt publication on one node, then run the same hook on a
    # different one. The prior catalog includes an object it never sent.
    takeover = (
        attempt.replace("/support/", "/download/")
        + """
from archivebox.storage.workers import prepare_rerun
from django.utils import timezone
from archivebox.storage.backends import restore_snapshot
prefix = snapshot.output_dir.relative_to(storage.location).as_posix() + "/"
hook = Process.objects.create(machine=Machine.current(), parent=Process.current(), process_type="hook", status="exited", config_set_id=config_id)
"""
    )
    previous = (
        takeover
        + """
preview.parent.mkdir(parents=True)
preview.write_bytes(b"first attempt")
ArchiveResult.objects.create(snapshot=snapshot, plugin="screenshot", process=hook, status="succeeded",
    output_files={"screenshot.png": {"size": preview.stat().st_size}})
snapshot.write_index_jsonl()
assert snapshot.seal()
assert upload_capture(snapshot, storage, automatic=True)
File.objects.bulk_create([File(snapshot=snapshot, path=prefix + "screenshot/old.png", size=13)])
Snapshot.objects.filter(pk=snapshot.pk).update(status="started", retry_at=timezone.now())
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", previous], cwd=nodes[0][0], env=nodes[0][1], check=True)
    rerun = (
        takeover
        + """
restore_snapshot(snapshot)
assert preview.read_bytes() == b"first attempt"
prepare_rerun(snapshot, overwrite=True)
start = timezone.now()
preview.write_bytes(b"new screenshot")
result = snapshot.archiveresult_set.get(plugin="screenshot")
result.process = hook
result.start_ts = start
result.end_ts = timezone.now()
result.output_files = {"screenshot.png": {"size": preview.stat().st_size}}
result.save()
snapshot.downloaded_at = timezone.now()
snapshot.save(update_fields=["downloaded_at"])
snapshot.write_index_jsonl()
assert snapshot.seal()
# Another writer can publish an independent result after the local walk.
(remote / "late.txt").write_text(snapshot.url)
File.objects.bulk_create([File(snapshot=snapshot, path=prefix + "late.txt", size=len(snapshot.url))])
rows = File.objects.filter(snapshot=snapshot)
# A conflicting write prevents the new index and pruning, including
# during an incremental pass. Successful siblings may finish uploading.
before = (remote / "index.jsonl").read_bytes()
conflict = snapshot.output_dir / "extra.txt"
conflict.write_text(snapshot.url)
(remote / "extra.txt").write_text("different")
try:
    upload_capture(snapshot, storage, automatic=True)
except FileExistsError:
    assert (remote / "index.jsonl").read_bytes() == before
    assert rows.filter(path=prefix + "screenshot/old.png").exists()
else:
    raise AssertionError("unexpected overwrite")
(remote / "extra.txt").unlink()
assert upload_capture(snapshot, storage, since=timezone.now().timestamp() * 1e9, automatic=True)
assert (remote / "index.jsonl").read_bytes() == index.read_bytes()
assert (remote / "screenshot/screenshot.png").read_bytes() == preview.read_bytes()
entry = rows.get(path=prefix + "screenshot/screenshot.png")
assert (entry.size, entry.archiveresult_id, entry.process_id) == (14, result.pk, hook.pk)
assert rows.filter(path=prefix + "late.txt").exists()
assert not rows.filter(path=prefix + "screenshot/old.png").exists(), "stale row survived takeover"
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", rerun], cwd=nodes[2][0], env=nodes[2][1])
    assert result.returncode == 0, result.stderr

    # The first worker still has its crawl setup log after the second
    # worker takes over. Let the abandoned attempt see completion first.
    metadata = (
        common
        + """
import json
from archivebox.machine.models import Machine, Process
from archivebox.services.process_service import ProcessService
from archivebox.storage.backends import archive_storage
from archivebox.storage.workers import checkpoint_path, reconcile
from archivebox.services import create_bus

storage = archive_storage()
crawl = Crawl.objects.get()
index = crawl.output_dir / "index.jsonl"
published = bucket / index.relative_to(storage.location)
"""
    )
    setup = (
        metadata
        + """
ProcessService(create_bus(name="crawl_config")).record_crawl_config(Machine.current(), None, crawl)
index.parent.mkdir(parents=True, exist_ok=True)
index.write_text(json.dumps(Process.current().to_json(), default=str))
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", setup], cwd=nodes[0][0], env=nodes[0][1], check=True)
    run_archivebox_cmd(["manage", "shell", "-c", setup + "assert crawl.seal()"], cwd=nodes[2][0], env=nodes[2][1], check=True)
    interrupted = (
        metadata
        + """
before = index.read_bytes()
reconcile(storage, {})
assert not published.exists(), "abandoned crawl index was published"
assert index.read_bytes() == before
assert not checkpoint_path(storage, crawl).exists()
"""
    )
    result = run_archivebox_cmd(["manage", "shell", "-c", interrupted], cwd=nodes[0][0], env=nodes[0][1])
    assert result.returncode == 0, result.stderr
    publish_index = (
        metadata
        + """
reconcile(storage, {})
assert published.read_bytes() == index.read_bytes()
assert checkpoint_path(storage, crawl).exists()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", publish_index], cwd=nodes[2][0], env=nodes[2][1], check=True)
    check_index = (
        metadata
        + """
before = index.read_bytes()
saved = published.read_bytes()
assert saved != before
reconcile(storage, {})
assert published.read_bytes() == saved and index.read_bytes() == before
assert not checkpoint_path(storage, crawl).exists()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", check_index], cwd=nodes[0][0], env=nodes[0][1], check=True)

    # Reproduce an upgrade with a plugin-only catalog. Both peers start
    # with the same incomplete database, one with an abandoned local copy.
    gap = (
        capture
        + """
assert not index.exists()
assert (remote / "index.jsonl").is_file()
assert File.objects.filter(snapshot=snapshot, path__endswith="/index.jsonl").delete()[0] == 1
assert File.objects.filter(snapshot=snapshot, archiveresult__isnull=False).exists()
"""
    )
    run_archivebox_cmd(["manage", "shell", "-c", gap], cwd=nodes[1][0], env=nodes[1][1], check=True)
    start = (
        common
        + """
from archivebox.storage.workers import run
with override_settings(ARCHIVE_STORAGE_UPLOAD=False):
    run(catalog=True)
"""
    )
    workers = []
    try:
        for data, env in nodes[:2]:
            workers.append(run_archivebox_cmd(["manage", "shell", "-c", start], cwd=data, env=env, wait=False))
        verify = (
            capture
            + """
import time
deadline = time.monotonic() + 15
rows = File.objects.filter(snapshot=snapshot, path__endswith="/index.jsonl")
while not rows.exists():
    assert time.monotonic() < deadline, "storage worker missed the remote manifest"
    time.sleep(0.05)
entry = rows.get()
assert entry.archiveresult_id is None and entry.size == (remote / "index.jsonl").stat().st_size
assert not index.exists()
assert (remote / "screenshot/screenshot.png").read_bytes() == b"second attempt"
"""
        )
        run_archivebox_cmd(["manage", "shell", "-c", verify], cwd=nodes[1][0], env=nodes[1][1], check=True)
        assert all(worker.poll() is None for worker in workers)
    finally:
        for worker in workers:
            worker.terminate()
            worker.communicate(timeout=15)


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_unreadable_db_cannot_boot_with_local_storage(tmp_path, engine):
    import sys

    # A missing Unix socket gives a real connection error without depending
    # on an unused TCP port or affecting the other PostgreSQL tests.
    if engine == "postgres":
        env = pg_cli_env({"host": str(tmp_path), "port": 5432, "user": PG_TEST_USER}, unique_dbname())
    else:
        env = cli_env(ARCHIVEBOX_DATABASE_ENGINE="sqlite")
        (tmp_path / "index.sqlite3").write_bytes(b"not a SQLite database")
    result = subprocess.run(
        [sys.executable, "-c", "from archivebox.core.settings import STORAGES"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    backend = "PostgreSQL" if engine == "postgres" else "SQLite"
    assert f"Cannot load collection settings from {backend}" in result.stderr
    config = tmp_path / "ArchiveBox.conf"
    assert not config.exists() or "SECRET_KEY" not in config.read_text()


@pytest.mark.parametrize("engine", ["sqlite", "postgres"])
def test_independent_sonic_indexes_follow_the_same_collection(
    request,
    engine,
    initialized_archive,
    archivebox_daemon_server,
    recursive_test_site,
    tmp_path,
):
    import time

    from abx_plugins.plugins.search_backend_sonic.search import search
    from .conftest import _run_archivebox_manage_shell, get_free_port
    from .test_cli_server import _resolve_sonic_env

    sonic_env = _resolve_sonic_env(initialized_archive)
    if engine == "postgres":
        db_env = pg_cli_env(request.getfixturevalue("pg_server"), unique_dbname())
        sonic_env.update({key: value for key, value in db_env.items() if key.startswith("ARCHIVEBOX_DATABASE_")})
        run_archivebox_cmd(["init", "--quick", "--force"], cwd=initialized_archive, env=db_env, check=True)
    else:
        sonic_env["ARCHIVEBOX_DATABASE_NAME"] = str(initialized_archive / "index.sqlite3")
    server = archivebox_daemon_server(
        ARCHIVEBOX_MACHINE_ID="reader",
        SEARCH_BACKEND_ENGINE="sonic",
        PLUGINS="wget,search_backend_sonic",
        **sonic_env,
    )
    server.wait_for_workers(("worker_sonic", "worker_runner", "worker_maintenance"))
    peer = tmp_path / "writer"
    peer.mkdir()
    for folder in ("archive", "sonic"):
        (peer / folder).symlink_to(initialized_archive / folder, target_is_directory=True)

    def supervisor(action):
        _run_archivebox_manage_shell(
            server.data_dir,
            server.env,
            "from archivebox.workers.supervisord_util import supervisord;s = supervisord().get_existing_supervisord_process();" + action,
        )

    supervisor("assert s.stopProcess('worker_sonic', True)")
    env = cli_env(
        ARCHIVEBOX_MACHINE_ID="writer",
        PLUGINS="wget,search_backend_sonic",
        SEARCH_BACKEND_SONIC_PORT=str(get_free_port()),
        SEARCH_BACKEND_ENGINE="sonic",
    )
    env.update(sonic_env)
    run_archivebox_cmd(["init", "--quick", "--force"], cwd=peer, env=env, check=True)
    url = recursive_test_site["root_url"].rstrip("/") + "/about"
    other = recursive_test_site["root_url"].rstrip("/") + "/blog"
    run_archivebox_cmd(["add", "--plugins=wget,search_backend_sonic", url, other], cwd=peer, env=env, check=True, timeout=120)
    assert len(list((peer / "sonic").glob("*/config.cfg"))) == 2
    supervisor(
        "assert s.stopProcess('worker_maintenance', True); assert s.startProcess('worker_sonic', True); assert s.startProcess('worker_maintenance', True)",
    )

    # A URL/metadata match would hide a missing full-text posting.
    def wait_for_search(word, expected, cwd, source):
        deadline = time.monotonic() + 20
        while True:
            result = run_archivebox_cmd(["list", "--search=contents", "--csv=url", word], cwd=cwd, env=source, check=True)
            if result.stdout.strip() == expected:
                break
            assert time.monotonic() < deadline, result.stdout
            time.sleep(0.5)

    wait_for_search("semantic", url, server.data_dir, server.env)
    wait_for_search("discovery", other, server.data_dir, server.env)
    inspect = """
from archivebox.core.models import ArchiveResult
from archivebox.machine.models import Machine
for result in ArchiveResult.objects.filter(plugin='search_backend_sonic').select_related('snapshot', 'process__machine'):
    assert result.status == 'succeeded' and result.process.machine == Machine.current()
    print(result.snapshot.url, result.process_id)
"""
    before = dict(line.split() for line in _run_archivebox_manage_shell(peer, env, inspect).splitlines() if line.startswith("http"))
    assert set(before) == {url, other}
    # The maintenance worker remembers which recent snapshots it has scanned.
    # Restart it after flushing Sonic so it checks the same snapshots again.
    supervisor("assert s.stopProcess('worker_maintenance', True)")
    # An existing posting wins even when the archived text has changed.
    _run_archivebox_manage_shell(
        peer,
        env,
        """
from archivebox.core.models import Snapshot
for snapshot in Snapshot.objects.all():
    (snapshot.output_dir / 'wget' / 'notes.txt').write_text('Pomegranate')
""",
    )
    from sonic import IngestClient

    def update():
        run_archivebox_cmd(
            ["update", "--index-only", "--filter-type=exact", url],
            cwd=server.data_dir,
            env=server.env,
            check=True,
            timeout=120,
        )
        after = dict(line.split() for line in _run_archivebox_manage_shell(peer, env, inspect).splitlines() if line.startswith("http"))
        assert before == after

    update()
    assert search("pomegranate", environ=server.env) == []
    with IngestClient(
        "127.0.0.1",
        server.env["SEARCH_BACKEND_SONIC_PORT"],
        server.env.get("SEARCH_BACKEND_SONIC_PASSWORD", "SecretPassword"),
    ) as client:
        client.flush_bucket("archivebox", "snapshots")
    assert search("semantic", environ=server.env) == []
    update()
    wait_for_search("pomegranate", url, server.data_dir, server.env)
    assert search("discovery", environ=server.env) == []
    assert not run_archivebox_cmd(["list", "--search=contents", "--csv=url", "pomegranate"], cwd=peer, env=env, check=True).stdout.strip()
    supervisor("assert s.startProcess('worker_maintenance', True)")
    wait_for_search("discovery", other, server.data_dir, server.env)
    contact = recursive_test_site["root_url"].rstrip("/") + "/contact"
    run_archivebox_cmd(["add", "--plugins=wget,search_backend_sonic", contact], cwd=peer, env=env, check=True, timeout=120)
    wait_for_search("preserving", contact, server.data_dir, server.env)
    assert len(search("preserving", environ=server.env)) == 1
    assert len(search("pomegranate", environ=server.env)) == 2


def test_live_frame_transfer(pg_server, tmp_path):
    env = pg_cli_env(pg_server, unique_dbname())
    result = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=300)
    assert result.returncode == 0, result.stderr
    check = """
import asyncio
import hashlib
import os
from contextlib import suppress
from pathlib import Path

import psycopg
from abx_dl.config import GlobalConfig, RuntimeConfig
from abx_dl.models import Snapshot
from abx_dl.orchestrator import create_bus
from abx_dl.services.snapshot_service import SnapshotService
from django.db import connection
from uuid import uuid4

from archivebox import tests
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.progressmonitor.frames import request_frame, serve_frames
from archivebox.services.snapshot_preview import SnapshotPreview

crawl, task = uuid4(), uuid4()
frame = (Path(tests.__file__).parent / "fixtures/bablosoft-lazy-image/pic.jpg").read_bytes()
assert len(frame) > 7800
key = hashlib.sha256(os.path.abspath("archive").encode()).hexdigest()
path = Path("chrome_screencast") / key / "latest.jpg"
path.parent.mkdir(parents=True)
path.write_bytes(frame)

def receive():
    try:
        return request_frame(crawl, task, 0)
    finally:
        connection.close()

async def exchange():
    bus = create_bus(name="test_live_frame_transfer")
    snapshot = Snapshot(id=task.hex, url="https://www.postgresql.org/docs/current/", crawl_id=crawl.hex)
    service = SnapshotService(bus, url=snapshot.url, snapshot=snapshot, output_dir=Path("archive"),
                              catalog=get_plugin_catalog(), config=RuntimeConfig(user=GlobalConfig(), derived={}))
    listener = asyncio.create_task(serve_frames(crawl, {task.hex: SnapshotPreview(service)}, Path.cwd()))
    try:
        # LISTEN takes effect on commit. Wait for the subscribed
        # connection before sending the first viewer request.
        db = connection.settings_dict
        async with await psycopg.AsyncConnection.connect(
            dbname=db["NAME"], host=db["HOST"], port=db["PORT"], user=db["USER"], autocommit=True,
        ) as observer:
            while True:
                row = await observer.execute(
                    "SELECT 1 FROM pg_stat_activity WHERE query = %s AND state='idle'", (f'LISTEN "abx_frames_{crawl.hex}"',)
                )
                if await row.fetchone():
                    break
                if listener.done():
                    await listener
                    raise RuntimeError("Listener exited")
        received = await asyncio.to_thread(receive)
        assert received == frame
    finally:
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener
        service.close()
        await bus.destroy()

asyncio.run(asyncio.wait_for(exchange(), timeout=10))
"""
    result = run_archivebox_cmd(["manage", "shell", "-c", check], cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr
