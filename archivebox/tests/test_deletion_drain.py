"""The scheduled filesystem job drains pages without retrying failures in a loop."""

import json
import sqlite3
import textwrap
import time
from pathlib import Path

import pytest

from archivebox.tests.conftest import (
    cli_env,
    get_free_port,
    kill_processes_for_data_dir,
    run_archivebox_cmd,
    start_archivebox_server,
    stop_archivebox_process,
    wait_for_log,
)
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
def test_snapshot_cascade_reserves_writer_after_filesystem_cleanup(snapshot):
    from django.db import connection
    from archivebox.core.models import Snapshot

    output = snapshot.output_dir
    output.mkdir(parents=True, exist_ok=True)
    (output / "saved.txt").write_text("saved output")
    snapshot_id = snapshot.pk
    crawl = snapshot.crawl
    attempted = []
    previous_mode = getattr(connection, "transaction_mode")

    def competing_write_after_delete_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        # Observe the real collector's first transactional read, then attempt
        # a real independent commit in that read-to-write window. No query or
        # signal is replaced. WAL otherwise allows this to stale the reader.
        if connection.in_atomic_block and sql.lstrip().upper().startswith("SELECT") and not attempted:
            assert list(output.iterdir()) == [output / "DELETED_AT.txt"], (
                "Filesystem work must finish before the cascade reserves its writer"
            )
            writer = sqlite3.connect(connection.settings_dict["NAME"], timeout=0, isolation_level=None)
            try:
                writer.execute("UPDATE crawls_crawl SET notes=? WHERE id=?", ("competing commit", crawl.pk.hex))
                attempted.append("committed")
            except sqlite3.OperationalError as error:
                assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                attempted.append("reserved")
            finally:
                writer.close()
        return result

    with connection.execute_wrapper(competing_write_after_delete_read):
        snapshot.delete()
    assert attempted == ["reserved"]
    assert not Snapshot.objects.filter(pk=snapshot_id).exists()
    assert list(output.iterdir()) == [output / "DELETED_AT.txt"]
    assert getattr(connection, "transaction_mode") == previous_mode
    crawl.refresh_from_db()
    assert crawl.notes != "competing commit"
    # The short reservation ends with the cascade; other writers can proceed.
    with sqlite3.connect(connection.settings_dict["NAME"], timeout=0) as writer:
        writer.execute("UPDATE crawls_crawl SET notes=? WHERE id=?", ("after deletion", crawl.pk.hex))
    crawl.refresh_from_db()
    assert crawl.notes == "after deletion"


@pytest.mark.django_db(transaction=True)
def test_crawl_cascade_survives_concurrent_writer(snapshot, monkeypatch):
    from archivebox.base_models.models import ModelWithOutputDir
    from django.db import connection
    from archivebox.crawls.models import Crawl
    from archivebox.importers.models import ImporterRun, ImporterSource

    crawl = snapshot.crawl
    crawl_id = crawl.pk
    output = snapshot.output_dir
    output.mkdir(parents=True, exist_ok=True)
    (output / "saved.txt").write_text("saved output")
    unrelated = Crawl.objects.create(urls="https://archivebox.io/", status=Crawl.StatusChoices.SEALED)
    source = ImporterSource.objects.create(name="RSS", plugin="rss", feed="rss", created_by=crawl.created_by)
    run = ImporterRun.objects.create(source=source, crawl=crawl)
    attempted = []
    previous_mode = getattr(connection, "transaction_mode")

    def competing_write_after_delete_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if connection.in_atomic_block and sql.lstrip().upper().startswith("SELECT") and not attempted:
            writer = sqlite3.connect(connection.settings_dict["NAME"], timeout=0, isolation_level=None)
            try:
                writer.execute("UPDATE crawls_crawl SET notes=? WHERE id=?", ("competing commit", unrelated.pk.hex))
                attempted.append("committed")
            except sqlite3.OperationalError as error:
                assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                attempted.append("reserved")
            finally:
                writer.close()
        return result

    validate = ModelWithOutputDir.validate_output_paths_for_delete.__func__

    def observe_path_validation(cls, paths):
        assert not connection.in_atomic_block
        return validate(cls, paths)

    monkeypatch.setattr(ModelWithOutputDir, "validate_output_paths_for_delete", classmethod(observe_path_validation))
    with connection.execute_wrapper(competing_write_after_delete_read):
        crawl.delete()
    assert attempted == ["reserved"]
    assert getattr(connection, "transaction_mode") == previous_mode
    assert not Crawl.objects.filter(pk=crawl_id).exists()
    assert not type(snapshot).objects.filter(pk=snapshot.pk).exists()
    assert list(output.iterdir()) == [output / "DELETED_AT.txt"]
    run.refresh_from_db()
    assert run.crawl_id is None
    assert Crawl.objects.filter(pk=unrelated.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_scheduled_deletion_drains_past_failed_first_page(initialized_archive):
    from archivebox.core.models import Snapshot

    port = get_free_port()
    env = cli_env(server=True, port=port, disable_extractors=True)
    prepared = run_archivebox_cmd(
        [
            "manage",
            "shell",
            "-c",
            textwrap.dedent("""
                import json
                from archivebox.base_models.models import get_or_create_system_user_pk
                from archivebox.core.models import Snapshot
                from archivebox.crawls.models import Crawl

                # The default retry_at would schedule cleanup in the runner,
                # competing with deletion for the same crawl claim.
                crawl = Crawl.objects.create(
                    urls='https://archivebox.io/tests/deletion',
                    created_by_id=get_or_create_system_user_pk(), status='sealed', retry_at=None,
                )
                blocked = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status='deleting')
                path = blocked.output_dir
                path.mkdir(parents=True)
                (path / 'saved.txt').write_text('keep until deletion succeeds')
                path.chmod(0o500)
                for index in range(100):
                    Snapshot.objects.create(
                        url=f'https://archivebox.io/tests/deletion/{index}',
                        crawl=crawl, status='deleting',
                    )
                print(json.dumps({'blocked': str(blocked.pk), 'crawl': str(crawl.pk), 'path': str(path)}))
            """),
        ],
        cwd=initialized_archive,
        env=env,
    )
    assert prepared.returncode == 0, prepared.stderr or prepared.stdout
    fixture = json.loads(prepared.stdout.strip().splitlines()[-1])
    protected = Path(fixture["path"])
    worker_log = initialized_archive / "logs" / "worker_maintenance.log"
    server = None
    try:
        server = start_archivebox_server(initialized_archive, port=port, env=env, log_name="delete-drain-server.log")
        wait_for_log(worker_log, "PermissionError", timeout=30)
        deadline = time.monotonic() + 30
        with use_archivebox_db(initialized_archive):
            while Snapshot.objects.filter(crawl_id=fixture["crawl"]).exclude(pk=fixture["blocked"]).exists():
                assert server.poll() is None
                assert time.monotonic() < deadline, worker_log.read_text()
                time.sleep(0.1)
            assert Snapshot.objects.filter(pk=fixture["blocked"], status="deleting").exists()
        assert (protected / "saved.txt").read_text() == "keep until deletion succeeds"
        assert worker_log.read_text().count(f"Snapshot {fixture['blocked']} file deletion failed") == 1
    finally:
        protected.chmod(0o700)
        if server is not None:
            stop_archivebox_process(server)
        kill_processes_for_data_dir(initialized_archive)
