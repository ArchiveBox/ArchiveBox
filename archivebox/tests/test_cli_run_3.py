# ci-workers: 1
# The daemon cases wait for real runner ownership and crawl events within ten
# seconds. Concurrent collections also compete for the host's admission budget.
"""
Tests for archivebox run CLI command.

Tests cover:
- run with stdin JSONL (Crawl, Snapshot, ArchiveResult)
- create-or-update behavior (records with/without id)
- pass-through output (for chaining)
"""

import os
import signal
import subprocess

import pytest

from archivebox.tests.conftest import (
    cleanup_process_group,
    cli_env,
    create_test_url,
    parse_jsonl_output,
    run_archivebox_cmd,
    wait_for_log,
    wait_for_pid_to_disappear,
)

from .test_cli_run_1 import (
    RUN_TEST_ENV as RUN_TEST_ENV,
    _install_real_chrome_for_test as _install_real_chrome_for_test,
)


class TestRunWithCrawl:
    """Tests for `archivebox run` with Crawl input."""

    def test_run_with_new_crawl(self, initialized_archive):
        """Run processes a Crawl emitted by the public create command."""
        create_result = run_archivebox_cmd(
            ["crawl", "create", create_test_url()],
            cwd=initialized_archive,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert create_result.returncode == 0, create_result.stderr

        result = run_archivebox_cmd(
            ["run"],
            stdin=create_result.stdout,
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0, f"Command failed: {result.stderr}"

        # Should output the created Crawl
        records = parse_jsonl_output(result.stdout)
        crawl_records = [r for r in records if r.get("type") == "Crawl"]
        assert len(crawl_records) >= 1
        assert crawl_records[0].get("id")  # Should have an id now

    def test_run_with_existing_crawl(self, initialized_archive):
        """Run re-queues an existing Crawl (with id)."""
        url = create_test_url()

        # First create a crawl
        _cmd_result = run_archivebox_cmd(
            ["crawl", "create", url],
            cwd=initialized_archive,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        # Run with the existing crawl
        _cmd_result = run_archivebox_cmd(
            ["run"],
            stdin=stdout1,
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout2, _stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0
        records = parse_jsonl_output(stdout2)
        assert len(records) >= 1


class TestRunWithSnapshot:
    """Tests for `archivebox run` with Snapshot input."""

    def test_run_with_new_snapshot(self, initialized_archive):
        """Run processes a Snapshot emitted by the public create command."""
        create_result = run_archivebox_cmd(
            ["snapshot", "create", create_test_url()],
            cwd=initialized_archive,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert create_result.returncode == 0, create_result.stderr

        result = run_archivebox_cmd(
            ["run"],
            stdin=create_result.stdout,
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0, f"Command failed: {result.stderr}"

        records = parse_jsonl_output(result.stdout)
        snapshot_records = [r for r in records if r.get("type") == "Snapshot"]
        assert len(snapshot_records) >= 1
        assert snapshot_records[0].get("id")

    def test_run_with_existing_snapshot(self, initialized_archive):
        """Run re-queues an existing Snapshot (with id)."""
        url = create_test_url()

        # First create a snapshot
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        # Run with the existing snapshot
        _cmd_result = run_archivebox_cmd(
            ["run"],
            stdin=stdout1,
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout2, _stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0
        records = parse_jsonl_output(stdout2)
        assert len(records) >= 1

    def test_run_with_plain_url(self, initialized_archive):
        """Run accepts plain URL records (no type field)."""
        url = create_test_url()
        result = run_archivebox_cmd(
            ["run"],
            stdin=url + "\n",
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert len(records) >= 1


@pytest.mark.django_db(transaction=True)
class TestRunRecovery:
    def test_run_maintenance_logs_unfinished_crawl_repair(self, initialized_archive):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.tests.test_orm_helpers import use_archivebox_db

        old = timezone.now() - timedelta(hours=13)
        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.create(
                urls="https://example.com",
                created_by_id=get_or_create_system_user_pk(),
                status=Crawl.StatusChoices.STARTED,
                retry_at=None,
            )
            snapshot = Snapshot.objects.create(
                url="https://example.com",
                crawl=crawl,
                status=Snapshot.StatusChoices.QUEUED,
                retry_at=None,
            )
            Crawl.objects.filter(id=crawl.id).update(modified_at=old, retry_at=None)
            Snapshot.objects.filter(id=snapshot.id).update(modified_at=old, retry_at=None)
            crawl_id = crawl.id
            snapshot_id = snapshot.id

        result = run_archivebox_cmd(
            ["run", "--maintenance-only"],
            cwd=initialized_archive,
            timeout=90,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert "Repairing" in result.stderr
        assert "Resuming 1 Crawl(s) with pending URLs ready to archive" in result.stderr
        assert "interrupted before" in result.stderr
        assert "remaining URLs" in result.stderr

        with use_archivebox_db(initialized_archive):
            crawl = Crawl.objects.get(id=crawl_id)
            snapshot = Snapshot.objects.get(id=snapshot_id)
            assert crawl.status == Crawl.StatusChoices.QUEUED
            assert crawl.retry_at is not None
            assert snapshot.status == Snapshot.StatusChoices.QUEUED
            assert snapshot.retry_at is not None


class TestRunPassThrough:
    """Tests for pass-through behavior in `archivebox run`."""

    def test_run_passes_through_tag_emitted_by_cli(self, initialized_archive):
        """Run passes through a real non-runnable Tag record."""
        tag_result = run_archivebox_cmd(
            ["tag", "create", "run-input-tag"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert tag_result.returncode == 0, tag_result.stderr
        tag_record = parse_jsonl_output(tag_result.stdout)[0]

        result = run_archivebox_cmd(
            ["run"],
            stdin=tag_result.stdout,
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        tag_records = [record for record in records if record.get("type") == "Tag"]
        assert len(tag_records) == 1
        assert tag_records[0]["id"] == tag_record["id"]

    def test_run_outputs_all_processed_records(self, initialized_archive):
        """Run outputs all processed records for chaining."""
        url = create_test_url()
        create_result = run_archivebox_cmd(
            ["crawl", "create", url],
            cwd=initialized_archive,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert create_result.returncode == 0, create_result.stderr

        result = run_archivebox_cmd(
            ["run"],
            stdin=create_result.stdout,
            cwd=initialized_archive,
            timeout=120,
            env=RUN_TEST_ENV,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        # Should have at least the Crawl in output
        assert len(records) >= 1


class TestRunEmpty:
    """Tests for `archivebox run` edge cases."""

    def test_run_empty_stdin(self, initialized_archive):
        """Run with empty stdin returns success."""
        result = run_archivebox_cmd(
            ["run"],
            stdin="",
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0

    def test_run_no_runnable_records_to_process(self, initialized_archive):
        """Run with only a real non-runnable Tag reports no work."""
        tag_result = run_archivebox_cmd(
            ["tag", "create", "non-runnable-tag"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert tag_result.returncode == 0, tag_result.stderr

        result = run_archivebox_cmd(
            ["run"],
            stdin=tag_result.stdout,
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        assert "No records to process" in result.stderr


class TestRunDaemonMode:
    @pytest.mark.parametrize("stdin_kind", ["malformed", "valid-snapshot"])
    def test_run_daemon_ignores_piped_stdin_and_starts_real_runner(
        self,
        initialized_archive,
        tmp_path_factory,
        db,
        stdin_kind,
    ):
        from archivebox.core.models import Snapshot
        from archivebox.machine.models import Process
        from archivebox.tests.test_orm_helpers import use_archivebox_db

        snapshot_url = None
        if stdin_kind == "valid-snapshot":
            piped_source_archive = tmp_path_factory.mktemp("daemon-piped-source")
            init_result = run_archivebox_cmd(
                ["init", "--quick"],
                cwd=piped_source_archive,
                default_cli_env=True,
                disable_extractors=True,
            )
            assert init_result.returncode == 0, init_result.stderr
            snapshot_url = create_test_url()
            snapshot_result = run_archivebox_cmd(
                ["snapshot", "create", snapshot_url],
                cwd=piped_source_archive,
                default_cli_env=True,
                disable_extractors=True,
            )
            assert snapshot_result.returncode == 0, snapshot_result.stderr
            piped_stdin = snapshot_result.stdout
        else:
            piped_stdin = "{this is not jsonl}\n"

        env = cli_env(PLUGINS="__archivebox_test_no_plugins__")
        queued = run_archivebox_cmd(
            ["crawl", "create", create_test_url()],
            cwd=initialized_archive,
            env=env,
            timeout=60,
        )
        assert queued.returncode == 0, queued.stderr or queued.stdout
        daemon_log = initialized_archive / f"run-daemon-{stdin_kind}.log"
        daemon_log_handle = daemon_log.open("w", encoding="utf-8")
        proc = run_archivebox_cmd(
            ["run", "--daemon"],
            cwd=initialized_archive,
            env=env,
            stdin=subprocess.PIPE,
            stdout=daemon_log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            wait=False,
        )
        daemon_log_handle.close()
        assert proc.stdin is not None

        try:
            proc.stdin.write(piped_stdin)
            proc.stdin.close()

            wait_for_log(daemon_log, "[Crawl#", timeout=30)
            with use_archivebox_db(initialized_archive):
                started = Process.objects.filter(
                    process_type=Process.TypeChoices.ORCHESTRATOR,
                    status=Process.StatusChoices.RUNNING,
                    pid=proc.pid,
                ).exists()
            assert started
            # Discovery must not compete with daemon startup or the first crawl.
            assert not (initialized_archive / "cache/storage/rescan.json").exists()
            if snapshot_url is not None:
                with use_archivebox_db(initialized_archive):
                    assert not Snapshot.objects.filter(url=snapshot_url).exists()
        finally:
            os.kill(proc.pid, signal.SIGTERM)
            proc.wait(timeout=15)

        output = daemon_log.read_text(encoding="utf-8", errors="replace")
        assert proc.returncode == 143, output
        assert "No records to process" not in output

    def test_run_daemon_takeover_has_single_active_runner_gate(self, initialized_archive, db):
        from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
        from archivebox.machine.models import Process
        from archivebox.tests.test_orm_helpers import use_archivebox_db

        env = cli_env(PLUGINS="__archivebox_test_no_plugins__")

        def active_runners():
            with use_archivebox_db(initialized_archive):
                return [
                    proc
                    for proc in Process.objects.filter(
                        process_type=Process.TypeChoices.ORCHESTRATOR,
                        worker_type=RUNNER_ACTIVE_WORKER_TYPE,
                        status=Process.StatusChoices.RUNNING,
                        pwd=str(initialized_archive),
                    )
                    if proc.is_running
                ]

        queued = run_archivebox_cmd(["crawl", "create", create_test_url()], cwd=initialized_archive, env=env, timeout=60)
        assert queued.returncode == 0, queued.stderr or queued.stdout
        procs = []
        logs = []
        for index in range(2):
            log_path = initialized_archive / f"run-daemon-takeover-{index}.log"
            log_handle = log_path.open("w", encoding="utf-8")
            proc = run_archivebox_cmd(
                ["run", "--daemon"],
                cwd=initialized_archive,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                wait=False,
            )
            log_handle.close()
            procs.append(proc)
            logs.append(log_path)
            if index == 0:
                wait_for_log(log_path, "[Crawl#", timeout=30)
        try:
            wait_for_log(logs[1], f"Stopping older runner process (pid={procs[0].pid})", timeout=30)
            queued = run_archivebox_cmd(["crawl", "create", create_test_url()], cwd=initialized_archive, env=env, timeout=60)
            assert queued.returncode == 0, queued.stderr or queued.stdout
            wait_for_log(logs[1], "[Crawl#", timeout=30)
            active = active_runners()
            assert len(active) == 1
            active_pid = active[0].pid
            assert active_pid == procs[1].pid

            os.kill(active_pid, signal.SIGTERM)
            wait_for_pid_to_disappear(active_pid, timeout=15)
            replacement_log = initialized_archive / "run-daemon-takeover-replacement.log"
            replacement_log_handle = replacement_log.open("w", encoding="utf-8")
            replacement = run_archivebox_cmd(
                ["run", "--daemon"],
                cwd=initialized_archive,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=replacement_log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                wait=False,
            )
            replacement_log_handle.close()
            procs.append(replacement)
            queued = run_archivebox_cmd(["crawl", "create", create_test_url()], cwd=initialized_archive, env=env, timeout=60)
            assert queued.returncode == 0, queued.stderr or queued.stdout
            wait_for_log(replacement_log, "[Crawl#", timeout=30)
            recovered = active_runners()
            assert len(recovered) == 1
            assert recovered[0].pid == replacement.pid
            assert recovered[0].pid != active_pid
        finally:
            for proc in procs:
                cleanup_process_group(proc.pid)
                proc.wait(timeout=15)

    def test_run_daemon_retires_runner_from_previous_pid_namespace(self, initialized_archive, db):
        from django.utils import timezone

        from archivebox.core.takeover_util import RUNNER_ACTIVE_WORKER_TYPE
        from archivebox.machine.models import Machine, PROCESS_PID_NAMESPACE_KEY, Process
        from django_machine_process.models import get_current_pid_namespace
        from archivebox.tests.test_orm_helpers import use_archivebox_db

        env = cli_env(PLUGINS="__archivebox_test_no_plugins__")
        with use_archivebox_db(initialized_archive):
            stopped_runner = Process.objects.create(
                machine=Machine.current(),
                process_type=Process.TypeChoices.ORCHESTRATOR,
                worker_type=RUNNER_ACTIVE_WORKER_TYPE,
                status=Process.StatusChoices.RUNNING,
                pwd=str(initialized_archive),
                pid=1,
                started_at=timezone.now(),
                env={PROCESS_PID_NAMESPACE_KEY: f"{get_current_pid_namespace()}-stopped-container"},
            )
        queued = run_archivebox_cmd(["crawl", "create", create_test_url()], cwd=initialized_archive, env=env, timeout=60)
        assert queued.returncode == 0, queued.stderr or queued.stdout

        daemon_log = initialized_archive / "run-daemon-stopped-container.log"
        daemon_log_handle = daemon_log.open("w", encoding="utf-8")
        replacement = run_archivebox_cmd(
            ["run", "--daemon"],
            cwd=initialized_archive,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=daemon_log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            wait=False,
        )
        daemon_log_handle.close()

        try:
            wait_for_log(daemon_log, "[Crawl#", timeout=10)
            assert "Multiple orchestrators sharing a single collection is not officially supported" in daemon_log.read_text()
            with use_archivebox_db(initialized_archive):
                stopped_runner.refresh_from_db()
                assert stopped_runner.status == Process.StatusChoices.EXITED
                active_runner = Process.objects.get(
                    process_type=Process.TypeChoices.ORCHESTRATOR,
                    worker_type=RUNNER_ACTIVE_WORKER_TYPE,
                    status=Process.StatusChoices.RUNNING,
                    pwd=str(initialized_archive),
                )
                assert active_runner.pid == replacement.pid
        finally:
            cleanup_process_group(replacement.pid)
            replacement.wait(timeout=15)


@pytest.mark.django_db
class TestRunDueCrawlState:
    def test_idle_maintenance_repairs_archive_result_delete_at(self):
        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_pending_crawls

        crawl = Crawl.objects.create(
            urls="https://example.com/retention-repair",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
            config={"DELETE_AFTER": "2h"},
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com/retention-repair",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=None,
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="search_backend_sqlite",
            hook_name="on_Snapshot__90_index_sqlite.py",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
        )

        # ArchiveResult saves are the plugin-event hot path. They intentionally
        # do not resolve parent Snapshot/Crawl config on every write; the real
        # runner's idle maintenance pass owns missing delete_at repair.
        assert result.delete_at is None
        assert run_pending_crawls(daemon=False, maintenance_only=True) == 0

        result.refresh_from_db()
        assert result.delete_at is not None

    def test_maintenance_only_runner_does_not_start_regular_queued_crawls(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_pending_crawls

        now = timezone.now()
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=now,
        )
        snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, retry_at=now)
        assert snapshot.fs_version == Snapshot._fs_current_version()

        assert run_pending_crawls(daemon=False, maintenance_only=True) == 0

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == now
        assert crawl.snapshot_set.count() == 1
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at == now
        assert snapshot.archiveresult_set.count() == 0

    def test_maintenance_only_runner_clears_snapshot_tick_without_scheduling_archive_results(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_pending_crawls

        now = timezone.now()
        crawl = Crawl.objects.create(
            urls="https://example.com/disabled-result",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com/disabled-result",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=now,
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="disabled_plugin",
            hook_name="on_Snapshot__50_disabled",
            status=ArchiveResult.StatusChoices.QUEUED,
        )

        assert run_pending_crawls(daemon=False, maintenance_only=True) == 0

        snapshot.refresh_from_db()
        result.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        assert snapshot.fs_version == Snapshot._fs_current_version()
        assert snapshot.retry_at is None
        assert result.status == ArchiveResult.StatusChoices.QUEUED

    def test_maintenance_only_requeues_a_sealed_plugin_request_without_running_hooks(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_pending_crawls

        # A server upgraded with an explicit request on a sealed snapshot
        # must return it to the capture worker. Merely extending retry_at
        # strands it on the maintenance queue after every restart.
        crawl = Crawl.objects.create(
            urls="https://github.com/constantterm/gln",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url=crawl.urls,
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            config={"RETRY_PLUGINS": ["hashes"]},
            retry_at=timezone.now(),
        )
        assert run_pending_crawls(daemon=False, maintenance_only=True) == 0
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at <= timezone.now()
        assert snapshot.config["RETRY_PLUGINS"] == ["hashes"]
        assert not snapshot.archiveresult_set.exists()

    def test_snapshot_start_writes_short_future_lease(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=timezone.now(),
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=timezone.now(),
        )

        assert snapshot.advance_lifecycle()
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.STARTED
        assert snapshot.retry_at is not None
        assert snapshot.retry_at > timezone.now()

    @pytest.mark.django_db(transaction=True)
    def test_run_due_snapshot_does_not_dispatch_another_workers_lease(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connection
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine
        from archivebox.workers.runner import run_due_snapshot

        # Shared rate limits and browser sessions would switch dispatch
        # to a parent claim instead of the single-snapshot path.
        machine = Machine.current()
        machine.config = {"DOMAIN_RATE_LIMITS": {"*": {"min:iface__ip_public": 0}}}
        machine.save(update_fields=["config"])
        crawl = Crawl.objects.create(
            urls="https://spectrum.ieee.org/moon-radio-spectrum",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            config={"PLUGINS": "title", "CHROME_ISOLATION": "snapshot"},
        )
        snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, retry_at=timezone.now())

        def take_over():
            try:
                peer = Snapshot.objects.get(pk=snapshot.pk)
                assert peer.claim_processing_lock(refresh=True)
                assert peer.advance_lifecycle()
                return peer.retry_at
            finally:
                connection.close()

        deadline = None

        def race(execute, sql, params, many, context):
            nonlocal deadline
            # Expire the initial reservation immediately. Pause at the real
            # UPDATE so a second connection can take over without a sleep.
            if deadline is None and sql.startswith(f'UPDATE "{Snapshot._meta.db_table}"') and Snapshot.StatusChoices.STARTED in params:
                deadline = pool.submit(take_over).result()
            return execute(sql, params, many, context)

        with ThreadPoolExecutor(max_workers=1) as pool, connection.execute_wrapper(race):
            assert not run_due_snapshot(snapshot, lock_seconds=0)
        assert deadline is not None
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.STARTED
        assert snapshot.retry_at == deadline
        assert snapshot.downloaded_at is None
        assert not snapshot.archiveresult_set.exists()

    def test_due_started_snapshot_with_live_child_extends_lease_without_reset(self):
        import os
        from datetime import datetime

        import psutil
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process
        from archivebox.workers.runner import run_due_snapshot

        now = timezone.now()
        os_proc = psutil.Process(os.getpid())
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=now,
        )
        process = Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(),
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=datetime.fromtimestamp(os_proc.create_time(), tz=timezone.get_current_timezone()),
            cmd=os_proc.cmdline(),
            pwd=str(snapshot.output_dir / "title"),
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            process=process,
            plugin="title",
            hook_name="on_Snapshot__01_title",
            status=ArchiveResult.StatusChoices.STARTED,
            output_str="live work should not be reset",
            output_files={"partial.txt": {"size": 12}},
            output_size=12,
        )

        assert run_due_snapshot(snapshot, lock_seconds=60) is True

        snapshot.refresh_from_db()
        result.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.STARTED
        assert snapshot.retry_at is not None
        assert snapshot.retry_at > now
        assert result.status == ArchiveResult.StatusChoices.STARTED
        assert result.output_str == "live work should not be reset"
        assert result.output_files == {"partial.txt": {"size": 12}}
        assert result.output_size == 12

    def test_run_due_crawl_seals_finished_started_crawl(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=timezone.now(),
        )
        Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=None,
        )

        assert run_due_crawl(crawl, lock_seconds=10) is True

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.SEALED
        assert crawl.retry_at is None

    def test_run_due_crawl_preserves_next_future_snapshot_retry(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        future = timezone.now() + timedelta(hours=1)
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=timezone.now(),
        )
        Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=future,
        )

        assert run_due_crawl(crawl, lock_seconds=10) is True

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == future

    def test_run_due_crawl_preserves_next_future_started_snapshot_lease(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        future = timezone.now() + timedelta(minutes=5)
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=timezone.now(),
        )
        Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=future,
        )

        assert run_due_crawl(crawl, lock_seconds=10) is True

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == future

    def test_run_due_crawl_unlocks_null_retry_queued_snapshot(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=timezone.now(),
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=None,
        )

        assert run_due_crawl(crawl, lock_seconds=10) is True

        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at is not None
        assert snapshot.retry_at is not None


@pytest.mark.django_db
class TestRecoverOrchestratorStateRedFailureModes:
    def test_recovery_does_not_reconstruct_results_from_orphaned_processes(self):
        import json
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process

        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(url="https://example.com", crawl=crawl, status=Snapshot.StatusChoices.SEALED, retry_at=None)
        machine = Machine.current()
        iface = NetworkInterface.current(refresh=True)
        hook_name = "on_Snapshot__01_title.daemon.bg"
        older_start = timezone.now() - timedelta(minutes=2)
        newer_start = timezone.now() - timedelta(minutes=1)

        for started_at, output_str in ((older_start, "older title"), (newer_start, "newer title")):
            records = [
                {
                    "type": "ArchiveResult",
                    "plugin": "title",
                    "hook_name": hook_name,
                    "status": "succeeded",
                    "output_str": output_str,
                    "output_json": {"title": output_str},
                },
            ]
            if started_at == newer_start:
                records.append(
                    {
                        "type": "ArchiveResult",
                        "plugin": "title",
                        "hook_name": "on_Snapshot__02_other_title_hook",
                        "status": "failed",
                        "output_str": "wrong hook",
                    },
                )
            Process.objects.create(
                machine=machine,
                iface=iface,
                process_type=Process.TypeChoices.HOOK,
                worker_type="archiveresult",
                pwd=str(snapshot.output_dir / "title"),
                cmd=[f"{hook_name}.py"],
                status=Process.StatusChoices.EXITED,
                retry_at=None,
                exit_code=0,
                started_at=started_at,
                ended_at=started_at + timedelta(seconds=1),
                stdout="\n".join(json.dumps(record) for record in records),
            )

        recovered = recover_orchestrator_state(crawl_id=str(crawl.id))

        assert "archiveresults_missing_for_orphaned_hook_processes" not in recovered
        assert not ArchiveResult.objects.filter(snapshot=snapshot).exists()
        assert Process.objects.filter(pwd=str(snapshot.output_dir / "title")).count() == 2

    def test_global_recovery_skips_historical_hook_output_scan(self, tmp_path):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://example.com/old\nhttps://example.com/new",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=future,
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com/old",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=future,
        )
        historical_plugin_dir = tmp_path / str(snapshot.id) / "title"
        historical_plugin_dir.mkdir(parents=True)
        (historical_plugin_dir / "title.txt").write_text("preserved historical output")
        Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(refresh=True),
            process_type=Process.TypeChoices.HOOK,
            worker_type="archiveresult",
            pwd=str(historical_plugin_dir),
            cmd=["on_Snapshot__01_title.py"],
            status=Process.StatusChoices.EXITED,
            retry_at=None,
            exit_code=0,
            started_at=timezone.now() - timedelta(days=30),
            ended_at=timezone.now() - timedelta(days=30) + timedelta(seconds=1),
        )

        recovered = recover_orchestrator_state()

        assert recovered["snapshots_started_without_running_results"] == 1
        assert "archiveresults_missing_for_orphaned_hook_processes" not in recovered
        assert Snapshot.objects.filter(crawl=crawl, retry_at__lte=timezone.now()).count() == 1
        assert not ArchiveResult.objects.filter(snapshot=snapshot).exists()

    def test_recovery_does_not_seal_queued_snapshot_waiting_for_future_retry_even_with_final_results(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=future,
        )
        snapshot = Snapshot.objects.create(
            url="https://example.com",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=future,
        )
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="title",
            hook_name="on_Snapshot__01_title",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
        )

        recover_orchestrator_state()

        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at == future

    def test_recovery_does_not_seal_queued_crawl_waiting_for_future_retry_even_with_finished_snapshots(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=future,
        )
        Snapshot.objects.create(url="https://example.com", crawl=crawl, status=Snapshot.StatusChoices.SEALED, retry_at=None)

        recover_orchestrator_state()

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == future

    def test_recovery_unlocks_started_parent_to_future_retry_child_not_now(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://www.mathjax.org/",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=None,
        )
        Snapshot.objects.create(url="https://www.mathjax.org/", crawl=crawl, status=Snapshot.StatusChoices.QUEUED, retry_at=future)

        recover_orchestrator_state()

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == future

    def test_recovery_preserves_interrupted_result_and_requeues_parent_snapshot(self):
        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl

        crawl = Crawl.objects.create(
            urls="https://www.mathjax.org/",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://www.mathjax.org/",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=None,
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="title",
            hook_name="on_Snapshot__01_title",
            status=ArchiveResult.StatusChoices.STARTED,
            output_str="title.txt",
            output_files={"title.txt": {"size": 14, "mimetype": "text/plain"}},
            output_size=14,
        )
        output_path = snapshot.output_dir / "title" / "title.txt"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("previous title")
        previous_result = ArchiveResult.objects.filter(pk=result.pk).values().get()

        recover_orchestrator_state()

        result.refresh_from_db()
        snapshot.refresh_from_db()
        assert ArchiveResult.objects.filter(pk=result.pk).values().get() == previous_result
        assert output_path.read_text() == "previous title"
        assert result.status == ArchiveResult.StatusChoices.STARTED
        # Never resumed: the rerun from scratch overwrites the result in place.
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at is not None

    def test_recovery_preserves_started_archiveresult_with_exited_process(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process

        crawl = Crawl.objects.create(
            urls="https://revealjs.com/",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(url="https://revealjs.com/", crawl=crawl, status=Snapshot.StatusChoices.STARTED, retry_at=None)
        process = Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(refresh=True),
            process_type=Process.TypeChoices.HOOK,
            worker_type="archiveresult",
            pwd=str(snapshot.output_dir / "title"),
            cmd=["python", "--version"],
            status=Process.StatusChoices.EXITED,
            retry_at=None,
            exit_code=0,
            ended_at=timezone.now(),
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="title",
            hook_name="on_Snapshot__01_title",
            status=ArchiveResult.StatusChoices.STARTED,
            process=process,
        )

        recover_orchestrator_state()

        result.refresh_from_db()
        snapshot.refresh_from_db()
        assert result.status == ArchiveResult.StatusChoices.STARTED
        assert snapshot.retry_at is not None

    def test_recovery_does_not_reopen_sealed_snapshot_for_interrupted_result_projection(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process

        crawl = Crawl.objects.create(
            urls="https://pdfobject.com/pdf/sample-3pp.pdf",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://pdfobject.com/pdf/sample-3pp.pdf",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=None,
        )
        process = Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(refresh=True),
            process_type=Process.TypeChoices.HOOK,
            worker_type="archiveresult",
            pwd=str(snapshot.output_dir / "pdf"),
            cmd=["python", "--version"],
            status=Process.StatusChoices.EXITED,
            retry_at=None,
            exit_code=0,
            ended_at=timezone.now(),
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="pdf",
            hook_name="on_Snapshot__50_pdf",
            status=ArchiveResult.StatusChoices.STARTED,
            process=process,
        )

        recover_orchestrator_state()

        snapshot.refresh_from_db()
        result.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        assert snapshot.retry_at is None
        assert result.status == ArchiveResult.StatusChoices.STARTED

    def test_recovery_preserves_result_projection_when_unlocking_snapshot(self):
        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl

        crawl = Crawl.objects.create(
            urls="https://mermaid-js.github.io/mermaid/",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://mermaid-js.github.io/mermaid/",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=None,
        )
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="title",
            hook_name="on_Snapshot__01_title",
            status=ArchiveResult.StatusChoices.STARTED,
        )

        recover_orchestrator_state()

        snapshot.refresh_from_db()
        result.refresh_from_db()
        assert result.status == ArchiveResult.StatusChoices.STARTED
        assert snapshot.retry_at is not None

    @pytest.mark.django_db(transaction=True)
    def test_crawl_runner_does_not_start_future_retry_snapshots(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://example.com",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=future,
        )
        snapshot = Snapshot.objects.create(url="https://example.com", crawl=crawl, status=Snapshot.StatusChoices.QUEUED, retry_at=future)

        run_crawl(str(crawl.pk), selected_plugins=[], show_progress=False)

        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at == future
        assert snapshot.downloaded_at is None

    @pytest.mark.django_db(transaction=True)
    def test_crawl_runner_preserves_next_future_snapshot_retry(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=None,
        )
        Snapshot.objects.create(url="https://blog.sweeting.me", crawl=crawl, status=Snapshot.StatusChoices.QUEUED, retry_at=future)

        run_crawl(str(crawl.pk), selected_plugins=[], show_progress=False)

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == future

    def test_due_started_crawl_yields_to_due_child_snapshot(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        now = timezone.now()
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
        )
        snapshot = Snapshot.objects.create(
            url="https://blog.sweeting.me",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=now,
        )

        assert run_due_crawl(crawl, lock_seconds=10) is True

        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at is not None
        assert crawl.retry_at > timezone.now()
        assert snapshot.status == Snapshot.StatusChoices.STARTED
        assert snapshot.retry_at == now

    def test_interrupted_started_snapshot_resumes_first_without_preempting_running_crawl(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.crawls.base_algorithm import queue_policy

        # Recovery unlocks an interrupted capture with retry_at=now. Queued
        # children keep their original (older) retry_at, so retry_at order
        # alone would leave the half-finished capture behind the whole backlog.
        now = timezone.now()
        running = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now + timedelta(minutes=1),
        )
        Snapshot.objects.create(
            url="https://blog.sweeting.me/queued",
            crawl=running,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now - timedelta(hours=8),
        )
        interrupted = Crawl.objects.create(
            urls="https://docs.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now + timedelta(minutes=1),
        )
        Snapshot.objects.create(
            url="https://docs.sweeting.me",
            crawl=interrupted,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=now,
        )

        # A running crawl keeps its browser; the interrupted capture resumes
        # first once the outer scheduler picks work (oldest STARTED first).
        assert queue_policy().higher_priority(str(running.id), []) is False
        assert queue_policy().higher_priority(str(interrupted.id), []) is False
        from archivebox.crawls.base_algorithm import queue_policy

        due_started = Snapshot.objects.filter(retry_at__lte=timezone.now(), status=Snapshot.StatusChoices.STARTED)
        assert queue_policy().select(due_started) == Snapshot.objects.get(crawl=interrupted).id

    def test_newest_queued_crawl_preempts_older_without_reversing_its_urls(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.crawls.base_algorithm import queue_policy

        # Newest-first picks which submission goes next; it must not also
        # reverse an imported URL list so its last line is captured first.
        now = timezone.now()
        older = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=now - timedelta(minutes=10),
        )
        Snapshot.objects.create(
            url="https://blog.sweeting.me",
            crawl=older,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now - timedelta(minutes=10),
        )
        imported = Crawl.objects.create(
            urls="https://docs.sweeting.me/1\nhttps://docs.sweeting.me/2\nhttps://docs.sweeting.me/3",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=now - timedelta(minutes=3),
        )
        first, _second, _third = (
            Snapshot.objects.create(
                url=f"https://docs.sweeting.me/{index}",
                crawl=imported,
                status=Snapshot.StatusChoices.QUEUED,
                retry_at=now - timedelta(minutes=4 - index),
            )
            for index in (1, 2, 3)
        )

        active_snapshots = Snapshot.objects.filter(
            retry_at__lte=timezone.now(),
            crawl__status__in=Crawl.RUNNABLE_STATES,
            status__in=Snapshot.RUNNABLE_STATES,
        )
        assert queue_policy().next_task(active_snapshots) == first.id
        assert queue_policy().higher_priority(str(older.id), []) is True
        assert queue_policy().higher_priority(str(imported.id), []) is False

    def test_running_crawl_does_not_yield_to_older_backlog_of_another_started_crawl(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.crawls.base_algorithm import queue_policy

        now = timezone.now()
        running = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now + timedelta(minutes=1),
        )
        Snapshot.objects.create(
            url="https://blog.sweeting.me/next",
            crawl=running,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now - timedelta(hours=1),
        )
        older = Crawl.objects.create(
            urls="https://docs.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now + timedelta(minutes=1),
        )
        Snapshot.objects.create(
            url="https://docs.sweeting.me/older",
            crawl=older,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now - timedelta(hours=8),
        )

        assert queue_policy().higher_priority(str(running.id), []) is False

    def test_crawl_cancel_seals_started_children_and_preserves_unattempted_urls(self):
        from archivebox.workers.models import RETRY_AT_MAX
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import ArchiveResult, Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl, run_due_snapshot

        now = timezone.now()
        past = now - timedelta(minutes=5)
        future = now + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
        )
        queued = Snapshot.objects.create(
            url="https://blog.sweeting.me/queued",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=future,
        )
        started = Snapshot.objects.create(
            url="https://blog.sweeting.me/started",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=future,
        )
        paused = Snapshot.objects.create(
            url="https://blog.sweeting.me/paused",
            crawl=crawl,
            status=Snapshot.StatusChoices.PAUSED,
            retry_at=future,
        )
        already_due = Snapshot.objects.create(
            url="https://blog.sweeting.me/already-due",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=past,
        )
        maintenance = Snapshot.objects.create(
            url="https://blog.sweeting.me/maintenance",
            crawl=crawl,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=future,
        )
        ArchiveResult.objects.create(
            snapshot=maintenance,
            plugin="search_backend_sqlite",
            hook_name="on_Snapshot__90_index_sqlite",
            status=ArchiveResult.StatusChoices.QUEUED,
        )

        crawl.cancel()

        crawl.refresh_from_db()
        queued.refresh_from_db()
        started.refresh_from_db()
        paused.refresh_from_db()
        maintenance.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.SEALED
        assert crawl.retry_at is not None
        assert crawl.retry_at <= timezone.now()
        for snapshot in (queued, started, paused, already_due):
            assert snapshot.status != Snapshot.StatusChoices.SEALED
            assert snapshot.retry_at is not None
            assert snapshot.retry_at <= timezone.now()
            assert run_due_snapshot(snapshot, lock_seconds=60) is True
            snapshot.refresh_from_db()
            if snapshot is started:
                assert snapshot.status == Snapshot.StatusChoices.SEALED
                assert snapshot.retry_at is None
            else:
                assert (snapshot.status, snapshot.retry_at) == (Snapshot.StatusChoices.PAUSED, RETRY_AT_MAX)
        assert maintenance.status == Snapshot.StatusChoices.SEALED
        assert maintenance.retry_at == future
        assert run_due_crawl(crawl, lock_seconds=60) is True
        crawl.refresh_from_db()
        assert crawl.retry_at is None

    def test_crawl_cancel_reschedules_children_when_parent_was_already_sealed(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        future = timezone.now() + timedelta(days=1)
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://blog.sweeting.me/old-cancel",
            crawl=crawl,
            status=Snapshot.StatusChoices.STARTED,
            retry_at=future,
        )

        crawl.cancel()

        crawl.refresh_from_db()
        snapshot.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.SEALED
        assert crawl.retry_at is None
        assert snapshot.status == Snapshot.StatusChoices.STARTED
        assert snapshot.retry_at is not None
        assert snapshot.retry_at <= timezone.now()

        snapshot.status = Snapshot.StatusChoices.SEALED
        snapshot.retry_at = None
        snapshot.save(update_fields=["status", "retry_at", "modified_at"])
        crawl.refresh_from_db()
        sealed_modified_at = crawl.modified_at

        crawl.cancel()

        crawl.refresh_from_db()
        assert crawl.modified_at == sealed_modified_at

    def test_run_due_crawl_stale_started_object_cannot_resurrect_cancelled_crawl(self):
        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl
        from archivebox.workers.runner import run_due_crawl

        now = timezone.now()
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.STARTED,
            retry_at=now,
        )
        Snapshot.objects.create(
            url="https://blog.sweeting.me/queued",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
        )
        stale_crawl = Crawl.objects.get(pk=crawl.pk)

        crawl.cancel()
        assert run_due_crawl(stale_crawl, lock_seconds=60) is True

        crawl.refresh_from_db()
        assert crawl.status == Crawl.StatusChoices.SEALED
        assert crawl.retry_at is None

    def test_snapshot_seal_uses_retry_at_ownership_not_modified_at(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        now = timezone.now()
        crawl = Crawl.objects.create(
            urls="https://blog.sweeting.me",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.SEALED,
            retry_at=None,
        )
        snapshot = Snapshot.objects.create(
            url="https://blog.sweeting.me/owned-seal",
            crawl=crawl,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=now,
        )

        assert Snapshot.claim_for_worker(snapshot, lock_seconds=60) is True
        Snapshot.objects.filter(pk=snapshot.pk).update(
            downloaded_at=now,
            modified_at=now + timedelta(seconds=1),
        )

        snapshot.seal()
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        assert snapshot.retry_at is None
        assert snapshot.downloaded_at == now

    def test_recovery_reschedules_stale_due_crawl_even_with_unrelated_process_path_containing_crawl_id(self):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.base_models.models import get_or_create_system_user_pk
        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.crawls.models import Crawl
        from archivebox.machine.models import Machine, NetworkInterface, Process

        old = timezone.now() - timedelta(hours=13)
        crawl = Crawl.objects.create(
            urls="https://github.com/nodeca/pica",
            created_by_id=get_or_create_system_user_pk(),
            status=Crawl.StatusChoices.QUEUED,
            retry_at=old,
        )
        Crawl.objects.filter(id=crawl.id).update(modified_at=old, retry_at=old)
        Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(refresh=True),
            process_type=Process.TypeChoices.HOOK,
            worker_type="archiveresult",
            pwd=f"/tmp/not-an-archivebox-child/{crawl.id}/title",
            cmd=["python", "--version"],
            status=Process.StatusChoices.EXITED,
            retry_at=None,
            exit_code=0,
            ended_at=timezone.now(),
        )

        recovered = recover_orchestrator_state()

        crawl.refresh_from_db()
        assert "stale_active_crawls_unlocked" not in recovered
        assert crawl.status == Crawl.StatusChoices.QUEUED
        assert crawl.retry_at == old

    def test_recovery_does_not_crash_on_invalid_utf8_process_logs(self, tmp_path):
        from datetime import timedelta

        from django.utils import timezone

        from archivebox.core.recovery_util import recover_orchestrator_state
        from archivebox.machine.models import Machine, NetworkInterface, Process

        runtime_dir = tmp_path / "https_example_com" / ".hooks" / "on_Snapshot__01_title.py"
        runtime_dir.mkdir(parents=True)
        (runtime_dir / "stdout.log").write_bytes(b"\\xff\\xfe\\xfa")
        process = Process.objects.create(
            machine=Machine.current(),
            iface=NetworkInterface.current(refresh=True),
            process_type=Process.TypeChoices.HOOK,
            worker_type="archiveresult",
            pwd=str(tmp_path / "https_example_com"),
            cmd=["on_Snapshot__01_title.py"],
            status=Process.StatusChoices.RUNNING,
            retry_at=None,
            pid=999999,
            started_at=timezone.now() - timedelta(hours=1),
            timeout=1,
        )

        recover_orchestrator_state()

        process.refresh_from_db()
        assert process.status == Process.StatusChoices.EXITED
