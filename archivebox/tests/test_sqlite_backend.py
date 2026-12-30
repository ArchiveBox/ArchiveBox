"""SQLite connection reuse across short-lived request threads.

Django's ASGI handler gives every request a new thread, so per-thread
connections were opened and closed on every request. These tests drive real
DatabaseWrapper instances against real SQLite files, one wrapper per thread,
exactly like Django's thread-local connection handler does under ASGI.
"""

import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection
from django.conf import settings
from django.test import override_settings

from archivebox.core.sqlite_backend.base import DatabaseWrapper
from django_sqlite_backend.base import close_idle_connections

# pytest-django blocks all connections unless the test opts in.
pytestmark = pytest.mark.django_db


def _run_in_new_thread(fn):
    result = {}

    def target():
        try:
            result["value"] = fn()
        except BaseException as err:  # surfaced in the test thread below
            result["error"] = err

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


def _request(db_path, *statements):
    """One request: a fresh thread-local wrapper that runs SQL and then closes."""

    def run():
        db = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path)}, alias="sqlite-reuse-test")
        rows = []
        with db.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
                rows = cursor.fetchall()
        raw = db.connection
        db.close()
        return raw, rows

    return _run_in_new_thread(run)


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "reuse.sqlite3"
    sqlite3.connect(path).close()
    yield path
    close_idle_connections()


def test_closed_connection_is_reused_by_next_request_thread(db_path):
    first, _rows = _request(db_path, "CREATE TABLE item (name TEXT)", "INSERT INTO item VALUES ('saved')")
    second, rows = _request(db_path, "SELECT name FROM item")
    assert second is first
    assert rows == [("saved",)]
    # Connection setup still applies to the reused connection.
    _third, pragma_rows = _request(db_path, "PRAGMA foreign_keys")
    assert pragma_rows == [(1,)]
    _fourth, pragma_rows = _request(db_path, "PRAGMA synchronous")
    assert pragma_rows == [(1,)]


def test_uvicorn_uses_sqlites_default_cache_without_changing_cli_or_explicit_connections(initialized_archive):
    from archivebox.tests.conftest import cli_env

    probe = """
import sqlite3
import sys

if sys.argv[1] == "web":
    from archivebox.workers.http_server import WorkerApplication

    WorkerApplication.load()
else:
    from archivebox.config.django import setup_django

    setup_django()

from django.db import connection
from archivebox.core.sqlite_backend.base import DatabaseWrapper

with connection.cursor() as cursor:
    cursor.execute("PRAGMA cache_size")
    actual, = cursor.fetchone()
    cursor.execute("PRAGMA foreign_keys")
    assert cursor.fetchone() == (1,)

with sqlite3.connect(":memory:") as stock:
    expected, = stock.execute("PRAGMA cache_size").fetchone()
if sys.argv[1] == "cli":
    expected = -131072
assert actual == expected, (sys.argv[1], actual, expected)

from django_sqlite_backend.base import prepare_list_query
from django.test import override_settings
from django.conf import settings

# A list query may reuse more of SQLite's own pages only on a worker with
# spare RAM. CLI settings and explicit connection budgets take precedence.
with override_settings(CONFIG=settings.CONFIG.model_copy(update={"MEMORY_MIN_FREE": 0})):
    from archivebox.workers.resource_admission import resource_admission
    spare = resource_admission.memory_headroom(minimum_free=0, include_swap=False, respect_high=True)
    prepare_list_query(connection)
    after_list, = connection.connection.execute("PRAGMA cache_size").fetchone()
    assert after_list == (-65536 if sys.argv[1] == "web" and spare >= 1024**3 else expected)
    # A second simultaneous checkout cannot grow another list cache.
    second = DatabaseWrapper(connection.settings_dict.copy(), alias=connection.alias)
    second.ensure_connection()
    prepare_list_query(second)
    assert second.connection.execute("PRAGMA cache_size").fetchone() == (expected,)
    warm = connection.connection
    connection.close()
    second.close()
    connection.ensure_connection()
    if after_list != expected:
        assert connection.connection is warm
with override_settings(CONFIG=settings.CONFIG.model_copy(update={"MEMORY_MIN_FREE": 2**60})):
    connection.close()
    connection.ensure_connection()
    prepare_list_query(connection)
    assert connection.connection.execute("PRAGMA cache_size").fetchone() == (expected,)

options = {**connection.settings_dict["OPTIONS"]}
options["init_command"] += "PRAGMA cache_size = -8192;"
explicit = DatabaseWrapper({**connection.settings_dict, "OPTIONS": options}, alias="sqlite-explicit-test")
try:
    with explicit.cursor() as cursor:
        prepare_list_query(explicit)
        cursor.execute("PRAGMA cache_size")
        assert cursor.fetchone() == (-8192,)
finally:
    explicit.close()
"""
    for mode in ("cli", "web"):
        result = subprocess.run(
            [sys.executable, "-c", probe, mode],
            cwd=initialized_archive,
            env=cli_env(disable_extractors=True),
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{mode}: {result.stdout}\n{result.stderr}"


@pytest.mark.parametrize("minimum_free", [0, 2**60])
def test_concurrent_request_bursts_reuse_initialized_connections(db_path, minimum_free):
    _request(db_path, "CREATE TABLE item (name TEXT)", "INSERT INTO item VALUES ('saved')")
    statements = []

    def burst():
        barrier = threading.Barrier(8)

        def request(_):
            options = {**connection.settings_dict["OPTIONS"]}
            options["init_command"] += "PRAGMA cache_size=-8192;"
            db = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path), "OPTIONS": options}, alias="sqlite-reuse-test")
            try:
                with db.cursor() as cursor:
                    cursor.execute("SELECT name FROM item")
                    rows = cursor.fetchall()
                    cursor.execute("PRAGMA cache_size")
                    assert cursor.fetchone() == (-8192,)
                raw = db.connection
                raw.set_trace_callback(statements.append)
                # Every request owns its own live connection before any can
                # return it. A second real burst must reuse all eight handles.
                barrier.wait(timeout=10)
                return raw, rows
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(request, range(8)))
        assert all(rows == [("saved",)] for _raw, rows in results)
        handles = {raw for raw, _rows in results}
        assert len(handles) == 8
        return handles

    with override_settings(CONFIG=settings.CONFIG.model_copy(update={"MEMORY_MIN_FREE": minimum_free})):
        assert burst() == burst()
    # Repeated real request bursts must retain their read caches while RAM is
    # available, and release idle pages when the collection's reserve is unmet.
    assert ("PRAGMA shrink_memory" in statements) == bool(minimum_free)


@override_settings(CONFIG=settings.CONFIG.model_copy(update={"MEMORY_MIN_FREE": 2**60}))
def test_pool_drain_during_page_cache_release_closes_removed_connection(db_path):
    first = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path)}, alias="sqlite-reuse-test")
    with first.cursor() as cursor:
        cursor.execute("SELECT 1")
    first_raw = first.connection
    ready = threading.Event()
    close_second = threading.Event()
    shrinking = threading.Event()
    finish_shrinking = threading.Event()

    def trace(statement):
        if statement == "PRAGMA shrink_memory":
            # Pause a real SQLite statement after the old idle handle has
            # been removed, so an explicit drain crosses that ownership gap.
            shrinking.set()
            finish_shrinking.wait(timeout=10)

    first_raw.set_trace_callback(trace)

    def request():
        second = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path)}, alias="sqlite-reuse-test")
        try:
            with second.cursor() as cursor:
                cursor.execute("SELECT 2")
                assert cursor.fetchone() == (2,)
            second_raw = second.connection
            ready.set()
            assert close_second.wait(timeout=10)
            return second_raw
        finally:
            second.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(request)
        try:
            assert ready.wait(timeout=10)
            first.close()
            close_second.set()
            assert shrinking.wait(timeout=10)
            close_idle_connections()
        finally:
            close_second.set()
            finish_shrinking.set()
        second_raw = result.result(timeout=10)
    for raw in (first_raw, second_raw):
        with pytest.raises(sqlite3.ProgrammingError):
            raw.execute("SELECT 1")


@pytest.mark.parametrize("mode", ["OFF", "MEMORY"])
def test_collection_configuration_rejects_non_durable_journals(mode):
    from archivebox.config.common import DatabaseConfig
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="SQLITE_JOURNAL_MODE"):
        DatabaseConfig.model_validate({"SQLITE_JOURNAL_MODE": mode})


def test_connection_closed_inside_transaction_is_really_closed(db_path):
    first, _rows = _request(db_path, "BEGIN", "CREATE TABLE pending (name TEXT)")
    second, rows = _request(db_path, "SELECT name FROM sqlite_master WHERE name = 'pending'")
    assert second is not first
    assert rows == []
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")


def test_replaced_database_file_is_not_reused(db_path):
    first, _rows = _request(db_path, "CREATE TABLE old_file (name TEXT)")
    replacement = db_path.with_name("replacement.sqlite3")
    sqlite3.connect(replacement).close()
    os.replace(replacement, db_path)

    second, rows = _request(db_path, "SELECT name FROM sqlite_master WHERE name = 'old_file'")
    assert second is not first
    assert rows == []
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")


def test_database_replaced_during_request_is_not_pooled(db_path):
    db = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path)}, alias="sqlite-reuse-test")
    with db.cursor() as cursor:
        cursor.execute("CREATE TABLE old_file (name TEXT)")
    first = db.connection
    replacement = db_path.with_name("replacement.sqlite3")
    sqlite3.connect(replacement).close()
    os.replace(replacement, db_path)
    db.close()

    second, rows = _request(db_path, "SELECT name FROM sqlite_master WHERE name = 'old_file'")
    assert rows == []
    assert second is not first
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")


def test_busy_commit_never_reports_success_after_rolling_back(db_path):
    """A real rollback-journal reader blocks COMMIT, not the preceding write."""
    from django.db import OperationalError

    options = {**connection.settings_dict["OPTIONS"], "init_command": "PRAGMA journal_mode=DELETE; PRAGMA busy_timeout=1;"}
    db = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path), "OPTIONS": options}, alias="commit-safety-test")
    reader = sqlite3.connect(db_path)
    try:
        with db.cursor() as cursor:
            cursor.execute("CREATE TABLE evidence (value TEXT)")
        reader.execute("BEGIN")
        assert reader.execute("SELECT * FROM evidence").fetchall() == []
        db.set_autocommit(False)
        with db.cursor() as cursor:
            cursor.execute("INSERT INTO evidence VALUES ('must survive successful commit')")
        with pytest.raises(OperationalError, match="locked"):
            db.commit()
        assert db.connection.in_transaction
        reader.rollback()
        db.commit()
        assert reader.execute("SELECT * FROM evidence").fetchall() == [("must survive successful commit",)]
    finally:
        reader.close()
        db.close()


def test_wal_snapshot_conflict_does_not_restart_explicit_transaction(db_path):
    from django.db import OperationalError

    db = DatabaseWrapper({**connection.settings_dict, "NAME": str(db_path)}, alias="snapshot-safety-test")
    other = sqlite3.connect(db_path)
    try:
        with db.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout=1")
            cursor.execute("CREATE TABLE evidence (value INTEGER)")
            cursor.execute("INSERT INTO evidence VALUES (1)")
            cursor.execute("BEGIN")
            cursor.execute("SELECT value FROM evidence")
            assert cursor.fetchone() == (1,)
            other.execute("UPDATE evidence SET value = 2")
            other.commit()
            with pytest.raises(OperationalError, match="locked"):
                cursor.execute("UPDATE evidence SET value = 3")
            assert db.connection.in_transaction
            cursor.execute("SELECT value FROM evidence")
            assert cursor.fetchone() == (1,)
        db.rollback()
        assert other.execute("SELECT value FROM evidence").fetchone() == (2,)
    finally:
        other.close()
        db.close()
