"""Exercise queued deletion in the existing runner with a real server."""

import json
import textwrap
import time
from pathlib import Path

import pytest

from archivebox.tests.conftest import (
    cli_env,
    get_free_port,
    kill_processes_for_data_dir,
    resolve_abxpkg_chrome_env,
    run_archivebox_cmd,
    start_archivebox_server,
    stop_archivebox_process,
    wait_for_log,
)
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("restart", [False, True])
def test_runner_retries_failed_deletion_without_blocking_captures(initialized_archive, recursive_test_site, restart):
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.machine.models import Process

    port = get_free_port()
    env = cli_env(
        live=True,
        server=True,
        port=port,
        PLUGINS="title",
        USE_CHROME="True",
        SAVE_WGET="False",
        SAVE_TITLE="True",
        SEARCH_BACKEND_ENGINE="sqlite",
    )
    # Measure captures while deletion retries, not a cold browser installation.
    # Without setup, only the first case spends its capture deadline installing
    # Chrome; later cases silently benefit from the shared binary cache.
    env.update(resolve_abxpkg_chrome_env(Path(env["ABXPKG_LIB_DIR"]), env))
    prepared = run_archivebox_cmd(
        [
            "manage",
            "shell",
            "-c",
            "import json; from archivebox.crawls.models import Crawl; "
            "from archivebox.core.models import Snapshot, ArchiveResult; "
            "from archivebox.base_models.models import get_or_create_system_user_pk; "
            # A sealed crawl has no retry scheduled. Otherwise the runner
            # can claim the parent during the maintenance worker’s deletion pass.
            "c=Crawl.objects.create(urls='https://example.com/delete',created_by_id=get_or_create_system_user_pk(),status='sealed',retry_at=None); "
            "s=Snapshot.objects.create(url='https://example.com/delete',crawl=c,status='deleting'); "
            "p=s.output_dir/'wget'; p.mkdir(parents=True,exist_ok=True); "
            "(p/'index.html').write_text('keep this until cleanup succeeds'); "
            "ArchiveResult.objects.create(snapshot=s,plugin='wget',hook_name='on_Snapshot__06_wget',status='succeeded'); "
            "p.chmod(0o500); print(json.dumps({'id':str(s.pk),'path':str(p)}))",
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
        server = start_archivebox_server(initialized_archive, port=port, env=env, log_name="delete-worker-server.log")
        wait_for_log(worker_log, "PermissionError", timeout=30)
        with use_archivebox_db(initialized_archive):
            assert Process.objects.filter(worker_type="worker_maintenance", status="running").exists()
            assert not Process.objects.filter(worker_type="worker_snapshot_delete").exists()
            assert Snapshot.objects.filter(pk=fixture["id"], status="deleting").exists()
            assert ArchiveResult.objects.filter(snapshot_id=fixture["id"]).exists()
            # Queue another snapshot after the runner's startup maintenance.
            # A failed removal must not delay an unrelated request until retention.
            previous = Snapshot.objects.get(pk=fixture["id"])
            fresh = Snapshot.objects.create(
                url="https://www.postgresql.org/docs/current/sql-delete.html",
                crawl=previous.crawl,
                status="sealed",
            )
            path = fresh.output_dir
            path.mkdir(parents=True, exist_ok=True)
            (path / "index.html").write_text("saved output")
            assert Snapshot.objects.filter(pk=fresh.pk).request_delete() == 1
            deadline = time.monotonic() + 12
            while Snapshot.objects.filter(pk=fresh.pk).exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not Snapshot.objects.filter(pk=fresh.pk).exists()
            assert list(path.iterdir()) == [path / "DELETED_AT.txt"]
            previous.refresh_from_db()
            assert previous.status == Snapshot.DELETING_STATE
            assert worker_log.read_text().count("file deletion failed; keeping its database row") == 1
        assert (protected / "index.html").is_file()
        added = run_archivebox_cmd(
            ["add", "--bg", "--plugins=title", recursive_test_site["root_url"]],
            cwd=initialized_archive,
            env=env,
        )
        assert added.returncode == 0, added.stderr or added.stdout
        deadline = time.monotonic() + 60
        with use_archivebox_db(initialized_archive):
            while time.monotonic() < deadline:
                captured = Snapshot.objects.filter(url=recursive_test_site["root_url"], status="sealed").first()
                if captured is not None:
                    break
                assert server.poll() is None
                time.sleep(0.1)
            else:
                pytest.fail((initialized_archive / "logs" / "worker_runner.log").read_text()[-12000:])
            result = ArchiveResult.objects.get(snapshot=captured, plugin="title", status="succeeded")
            assert result.output_files
            assert captured.title == "Root"
            # Maintenance and capture start independently. Only the completed
            # capture establishes that the runner has registered its process.
            assert Process.objects.filter(worker_type="worker_runner", status="running").exists()
            assert Process.objects.filter(worker_type="worker_maintenance", status="running").exists()
            assert Snapshot.objects.filter(pk=fixture["id"], status="deleting").exists()
        if restart:
            stop_archivebox_process(server)
            server = None
        protected.chmod(0o700)
        if restart:
            server = start_archivebox_server(initialized_archive, port=port, env=env, log_name="delete-restarted-server.log")
        deadline = time.monotonic() + 75
        with use_archivebox_db(initialized_archive):
            while Snapshot.objects.filter(pk=fixture["id"]).exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not Snapshot.objects.filter(pk=fixture["id"]).exists(), worker_log.read_text()
            assert not ArchiveResult.objects.filter(snapshot_id=fixture["id"]).exists()
        assert list(protected.parent.iterdir()) == [protected.parent / "DELETED_AT.txt"]
    finally:
        if protected.exists():
            protected.chmod(0o700)
        if server is not None:
            stop_archivebox_process(server)
        kill_processes_for_data_dir(initialized_archive)


@pytest.mark.parametrize(
    "entrypoint",
    ["run_pending_crawls(maintenance_only=True)", "Snapshot.delete_requested(batch_size=1, drain=True)"],
)
def test_deletion_releases_database_before_filesystem_io(initialized_archive, entrypoint):
    result = run_archivebox_cmd(
        [
            "manage",
            "shell",
            "-c",
            textwrap.dedent("""
                import json
                import sqlite3
                import sys
                from pathlib import Path
                from django.db import connection
                from archivebox.base_models.models import get_or_create_system_user_pk
                from archivebox.core.models import ArchiveResult, Snapshot
                from archivebox.crawls.models import Crawl
                from archivebox.workers.runner import run_pending_crawls

                # DELETE mode exposes both read-cursor and transaction locks.
                with connection.cursor() as cursor:
                    cursor.execute('PRAGMA journal_mode=DELETE')
                    assert cursor.fetchone()[0] == 'delete'
                crawl = Crawl.objects.create(
                    urls='https://example.com/delete',
                    created_by_id=get_or_create_system_user_pk(), status='sealed',
                )
                paths = set()
                snapshot_ids = []
                for i in range(2):
                    snapshot = Snapshot.objects.create(url=f'https://example.com/delete/{i}', crawl=crawl, status='deleting')
                    path = snapshot.output_dir
                    path.mkdir(parents=True, exist_ok=True)
                    (path / 'wget').mkdir()
                    (path / 'wget' / 'saved.html').write_text('real saved output')
                    ArchiveResult.objects.create(snapshot=snapshot, plugin='wget', status='succeeded')
                    paths.add(str(path))
                    snapshot_ids.append(snapshot.pk)
                checked = set()
                marked = set()

                def inspect_filesystem_operation(event, args):
                    if event == 'open' and isinstance(args[0], str) and args[0].endswith('/DELETED_AT.txt'):
                        directory = str(Path(args[0]).parent)
                        if directory not in paths or args[1] != 'x':
                            return
                        marked.add(directory)
                    elif event == 'shutil.rmtree' and str(Path(args[0]).parent) in paths:
                        directory = str(Path(args[0]).parent)
                        assert directory in marked
                        assert (Path(directory) / 'DELETED_AT.txt').stat().st_size
                        checked.add(directory)
                    else:
                        return
                    assert not connection.in_atomic_block
                    # Observe the real marker and removal calls. An
                    # independent writer must acquire its lock immediately.
                    writer = sqlite3.connect(connection.settings_dict['NAME'], timeout=0, isolation_level=None)
                    try:
                        writer.execute('BEGIN EXCLUSIVE')
                        writer.execute('UPDATE crawls_crawl SET notes=? WHERE id=?', ('concurrent write succeeded', crawl.pk.hex))
                        writer.execute('COMMIT')
                    finally:
                        writer.close()

                sys.addaudithook(inspect_filesystem_operation)
                RUN_DELETION()
                assert marked == checked == paths
                assert not Snapshot.objects.filter(crawl=crawl).exists()
                assert not ArchiveResult.objects.filter(snapshot_id__in=snapshot_ids).exists()
                assert all(list(Path(path).iterdir()) == [Path(path) / "DELETED_AT.txt"] for path in paths)
                crawl.refresh_from_db()
                assert crawl.notes == 'concurrent write succeeded'
                print(json.dumps({'verified_deletions': len(checked)}))
            """).replace("RUN_DELETION()", entrypoint),
        ],
        cwd=initialized_archive,
        env=cli_env(disable_extractors=True),
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"verified_deletions": 2}
