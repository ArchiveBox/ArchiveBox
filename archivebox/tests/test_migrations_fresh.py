#!/usr/bin/env python3
"""
Fresh install tests for ArchiveBox.

Tests that fresh installations work correctly with the current schema.
"""

import pytest
from django.db.migrations.recorder import MigrationRecorder

from archivebox.core.models import ArchiveResult, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.tests.test_orm_helpers import use_archivebox_db
from archivebox.tests.conftest import run_queued_crawls, cli_env

from .migrations_helpers import run_archivebox_migration_cmd

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("app", "last_migration"),
    [("core", "0062_snapshot_folders"), ("machine", "0023_repair_binary_field_indexes")],
)
def test_squashed_migration_preserves_historical_model_state(app, last_migration):
    from django.db.migrations.autodetector import MigrationAutodetector
    from django.db.migrations.loader import MigrationLoader

    # Compare against the recorded historical schema, not today's models: later
    # migrations must receive exactly the state they were written against.
    originals = MigrationLoader(None, replace_migrations=False)
    replacements = MigrationLoader(None)
    before = originals.project_state([(app, last_migration)])
    after = replacements.project_state([(app, f"0001_squashed_{last_migration}")])
    # GeneratedField contains another Field as output_field, so shallow object
    # equality compares different instances. Use Django's recursive comparison.
    assert getattr(MigrationAutodetector(before, after), "_detect_changes")().get(app, []) == []


def test_migration_eta_requires_measured_progress():
    from archivebox.misc.checks import migration_counters
    from django_migration_live_progress.history import migration_name
    from django_migration_live_progress.progress import migration_remaining

    # Sample from crawls.0018 while migrating 4,500 existing crawl configs.
    sample = migration_counters("\n1 642 4500 rows crawls.0018_freeze_crawl_config_snapshots")
    assert sample["eta"] == 6
    plan = migration_counters("\n1 642 4500 rows crawls.0018 3/5 9")
    assert migration_name(plan["name"]) == sample["name"]
    assert (plan["done"], plan["total"], plan["step"], plan["steps"], plan["eta"]) == (642, 4500, 3, 5, 14)
    schema = migration_counters("\n2 0 0 rows crawls.0018 3/5 10")
    assert (schema["unit"], schema["done"], schema["total"], schema["eta"]) == ("migrations", 2, 5, 15)
    assert migration_counters("\n0 0 0 rows crawls.0018 1/5 0")["eta"] is None
    assert migration_remaining(100, 2400, 60) == 23 * 60
    assert migration_remaining(0, 4500, 1) is None
    assert migration_remaining(642, 4500, 0) is None
    assert migration_remaining(642, None, 1) is None
    assert migration_remaining(4501, 4500, 15) is None


def test_redirected_progress_during_one_sql_statement(initialized_archive):
    # Keep SQLite inside execute() for multiple reporting intervals, without
    # inserting millions of records or relying on a row loop to emit updates.
    result = run_archivebox_migration_cmd(
        initialized_archive,
        [
            "manage",
            "shell",
            "-c",
            """
from django.db import connection
from archivebox.misc.progress import current_progress, migration_progress
with migration_progress("Checking", database=True, report_interval=0.02):
    with connection.cursor() as cursor:
        cursor.execute("SELECT SUM(a.id) FROM django_migrations a, django_migrations b, django_migrations c, django_migrations d WHERE d.id <= 5")
        assert cursor.fetchone()[0] > 0
assert current_progress.get() is None
""",
        ],
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stderr.splitlines() if "Reading django_migrations" in line and "VM steps" in line]
    assert len(lines) >= 2, result.stderr
    assert int(lines[-1].split()[-3].replace(",", "")) > int(lines[0].split()[-3].replace(",", ""))
    assert "VM steps" not in result.stdout
    assert "\x1b" not in result.stderr


def test_init_creates_database(tmp_path):
    """Fresh init should create database and directories."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Verify database was created
    assert (tmp_path / "index.sqlite3").exists(), "Database not created"
    # Verify archive directory exists
    assert (tmp_path / "archive").is_dir(), "Archive dir not created"
    assert "Applying core.0001_squashed_0062_snapshot_folders" in result.stdout
    assert "empty →" not in result.stdout
    assert "Applying core.0023_upgrade_to_0_9_0" not in result.stdout
    assert "Applying machine.0001_squashed_0023_repair_binary_field_indexes" in result.stdout
    assert "Applying machine.0005_converge_binary_model" not in result.stdout

    with use_archivebox_db(tmp_path):
        from archivebox.misc.db import migration_state

        pending, missing, _ = migration_state()
        assert pending == []
        assert missing == []


def test_status_after_init(tmp_path):
    """Status command should work after init."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(tmp_path, ["status"])
    assert result.returncode == 0, f"Status failed: {result.stderr}"


@pytest.mark.parametrize("command", ["status", "init"])
def test_startup_records_completed_replacements_without_changing_schema(initialized_archive, command):
    from django.db import connection
    from archivebox.misc.db import migration_state

    # Collections upgraded before a squash shipped have every original record
    # but no replacement record. Its schema is already the current schema.
    with use_archivebox_db(initialized_archive):
        recorder = MigrationRecorder(connection)
        replaced = ("machine", "0001_squashed_0023_repair_binary_field_indexes")
        recorder.record_unapplied(*replaced)
        before = set(recorder.applied_migrations())
        with connection.cursor() as cursor:
            cursor.execute("SELECT name, sql FROM sqlite_schema ORDER BY name")
            schema = cursor.fetchall()
        assert migration_state()[:2] == ([], [])
        assert set(recorder.applied_migrations()) == before

    result = run_archivebox_migration_cmd(initialized_archive, [command])
    assert result.returncode == 0, result.stdout + result.stderr

    with use_archivebox_db(initialized_archive):
        assert set(MigrationRecorder(connection).applied_migrations()) == before | {replaced}
        with connection.cursor() as cursor:
            cursor.execute("SELECT name, sql FROM sqlite_schema ORDER BY name")
            assert cursor.fetchall() == schema
            cursor.execute("PRAGMA integrity_check")
            assert cursor.fetchone() == ("ok",)


def test_add_url_after_init(tmp_path):
    """Should be able to add URLs after init with --index-only."""
    env = cli_env(disable_extractors=True)
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Add a URL with --index-only for speed
    result = run_archivebox_migration_cmd(tmp_path, ["add", "--index-only", "https://example.com"])
    assert result.returncode == 0, f"Add command failed: {result.stderr}"
    run_queued_crawls(tmp_path, env)

    with use_archivebox_db(tmp_path):
        assert Crawl.objects.count() >= 1, "No Crawl was created"
        assert Snapshot.objects.count() >= 1, "No Snapshot was created"


def test_list_after_add(tmp_path):
    """List command should show added snapshots."""
    env = cli_env(disable_extractors=True)
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(tmp_path, ["add", "--index-only", "https://example.com"])
    assert result.returncode == 0, f"Add failed: {result.stderr}"
    run_queued_crawls(tmp_path, env)

    result = run_archivebox_migration_cmd(tmp_path, ["list"])
    assert result.returncode == 0, f"List failed: {result.stderr}"

    # Verify the URL appears in output
    output = result.stdout + result.stderr
    assert "example.com" in output, f"Added URL not in list output: {output[:500]}"


def test_migrations_table_populated(tmp_path):
    """Django migrations table should be populated after init."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    with use_archivebox_db(tmp_path):
        count = MigrationRecorder.Migration.objects.count()

    # Should have many migrations applied
    assert count > 10, f"Expected >10 migrations, got {count}"


def test_core_migrations_applied(tmp_path):
    """Core app migrations should be applied."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    with use_archivebox_db(tmp_path):
        migrations = list(
            MigrationRecorder.Migration.objects.filter(app="core").order_by("name").values_list("name", flat=True),
        )

    assert "0001_initial" in migrations


def test_snapshot_table_has_required_columns(tmp_path):
    """Snapshot table should have all required columns."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    columns = {field.column for field in Snapshot._meta.local_fields}

    required = {"id", "url", "timestamp", "title", "status", "created_at", "modified_at"}
    for col in required:
        assert col in columns, f"Missing column: {col}"


def test_archiveresult_table_has_required_columns(tmp_path):
    """ArchiveResult table should have all required columns."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    columns = {field.column for field in ArchiveResult._meta.local_fields}

    required = {"id", "snapshot_id", "plugin", "status", "created_at", "modified_at"}
    for col in required:
        assert col in columns, f"Missing column: {col}"


def test_tag_table_has_required_columns(tmp_path):
    """Tag table should have all required columns."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    columns = {field.column for field in Tag._meta.local_fields}

    required = {"id", "name"}
    for col in required:
        assert col in columns, f"Missing column: {col}"


def test_crawl_table_has_required_columns(tmp_path):
    """Crawl table should have all required columns."""
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    columns = {field.column for field in Crawl._meta.local_fields}

    required = {"id", "urls", "status", "created_at", "created_by_id"}
    for col in required:
        assert col in columns, f"Missing column: {col}"


def test_add_urls_separately(tmp_path):
    """Should be able to add multiple URLs one at a time."""
    env = cli_env(disable_extractors=True)
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Add URLs one at a time
    result = run_archivebox_migration_cmd(tmp_path, ["add", "--index-only", "https://example.com"])
    assert result.returncode == 0, f"Add 1 failed: {result.stderr}"

    result = run_archivebox_migration_cmd(tmp_path, ["add", "--index-only", "https://example.org"])
    assert result.returncode == 0, f"Add 2 failed: {result.stderr}"
    run_queued_crawls(tmp_path, env)

    with use_archivebox_db(tmp_path):
        snapshot_count = Snapshot.objects.count()
        crawl_count = Crawl.objects.count()
    assert snapshot_count == 2, f"Expected 2 snapshots, got {snapshot_count}"
    assert crawl_count == 2, f"Expected 2 Crawls, got {crawl_count}"


def test_snapshots_linked_to_crawls(tmp_path):
    """Each snapshot should be linked to a crawl."""
    env = cli_env(disable_extractors=True)
    result = run_archivebox_migration_cmd(tmp_path, ["init"])
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(tmp_path, ["add", "--index-only", "https://example.com"])
    assert result.returncode == 0, f"Add failed: {result.stderr}"
    run_queued_crawls(tmp_path, env)

    with use_archivebox_db(tmp_path):
        row = Snapshot.objects.filter(url="https://example.com").values_list("crawl_id", flat=True).first()
    assert row is not None, "Snapshot not found"
    assert row is not None, "Snapshot should have a crawl_id"
