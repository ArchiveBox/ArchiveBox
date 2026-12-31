#!/usr/bin/env python3

"""
archivebox run [--daemon] [--crawl-id=...] [--snapshot-id=...] [--binary-id=...]

Unified command for processing queued work on the shared abx-dl bus.

Modes:
    - With stdin JSONL: Process piped records, exit when complete
    - Without stdin (TTY): Run the background runner in foreground until killed
    - --crawl-id: Run the crawl runner for a specific crawl only
    - --snapshot-id: Run a specific snapshot through its parent crawl
    - --binary-id: Emit a BinaryRequestEvent for a specific Binary row

Examples:
    # Run the background runner in foreground
    archivebox run

    # Run as daemon (don't exit on idle)
    archivebox run --daemon

    # Process specific records (pipe any JSONL type, exits when done)
    archivebox snapshot list --status=queued | archivebox run
    archivebox archiveresult list --status=failed | archivebox run
    archivebox crawl list --status=queued | archivebox run

    # Mixed types work too
    cat mixed_records.jsonl | archivebox run

    # Run the crawl runner for a specific crawl
    archivebox run --crawl-id=019b7e90-04d0-73ed-adec-aad9cfcd863e

    # Run one snapshot from an existing crawl
    archivebox run --snapshot-id=019b7e90-5a8e-712c-9877-2c70eebe80ad

    # Run one queued binary install directly on the bus
    archivebox run --binary-id=019b7e90-5a8e-712c-9877-2c70eebe80ad
"""

__package__ = "archivebox.cli"
__command__ = "archivebox run"

import asyncio
import logging
import os
import signal
import sys
import time
from collections import defaultdict

import rich_click as click

from archivebox.cli import (
    cli_action_record,
    cli_can_create_record,
    cli_queryset,
    cli_user_is_restricted,
    get_cli_user_pk,
    require_cli_superuser,
)


logger = logging.getLogger(__name__)

RUNNER_DAEMON_ENV = "ARCHIVEBOX_RUNNER_DAEMON"


def _exit_daemon_runner_on_signal(sig: signal.Signals) -> None:
    # A supervised daemon must exit non-zero so supervisord restarts it, while
    # still unwinding the active crawl's hooks and persisted process state.
    raise SystemExit(128 + sig.value)


def process_stdin_records() -> int:
    """
    Process JSONL records from stdin.

    Create-or-update behavior:
    - Records WITHOUT id: Create via Model.from_json(), then queue
    - Records WITH id: Lookup existing, re-queue for processing

    Outputs JSONL of all processed records (for chaining).

    Handles Crawl and Snapshot work records. ArchiveResult records are accepted
    as references to their parent Snapshot and plugin.

    Returns exit code (0 = success, 1 = error).
    """
    from django.utils import timezone

    from archivebox.misc.jsonl import (
        read_stdin,
        write_record,
        TYPE_CRAWL,
        TYPE_SNAPSHOT,
        TYPE_ARCHIVERESULT,
        TYPE_BINARYREQUEST,
        TYPE_BINARY,
    )
    from archivebox.core.models import Snapshot, ArchiveResult
    from archivebox.api.v1_core import _uuid_ref_query
    from archivebox.crawls.models import Crawl
    from django_supervisord_takeover.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals
    from archivebox.machine.models import Binary
    from archivebox.workers.runner import run_crawl
    from archivebox.services.binary_service import run_binary

    records = list(read_stdin())
    is_tty = sys.stdout.isatty()

    if not records:
        return 0  # Nothing to process

    created_by_id = get_cli_user_pk()
    queued_count = 0
    output_records = []
    full_crawl_ids: set[str] = set()
    snapshot_ids_by_crawl: dict[str, set[str]] = defaultdict(set)
    plugins_by_snapshot: dict[Snapshot, set[str]] = defaultdict(set)
    binary_ids: list[str] = []

    for record in records:
        record_type = record.get("type", "")
        record_id = record.get("id")

        try:
            if record_type == TYPE_CRAWL:
                if record_id:
                    # Existing crawl - re-queue
                    try:
                        crawl = cli_action_record(Crawl, id=record_id)
                    except Crawl.DoesNotExist:
                        if cli_user_is_restricted():
                            continue
                        crawl = Crawl.from_json(record, overrides={"created_by_id": created_by_id})
                else:
                    if not cli_can_create_record(Crawl, record):
                        continue
                    crawl = Crawl.from_json(record, overrides={"created_by_id": created_by_id})

                if crawl:
                    crawl.update_and_requeue(
                        status=Crawl.StatusChoices.QUEUED,
                        retry_at=timezone.now(),
                    )
                    full_crawl_ids.add(str(crawl.id))
                    output_records.append(crawl.to_json())
                    queued_count += 1

            elif record_type == TYPE_SNAPSHOT or (record.get("url") and not record_type):
                if record_id:
                    # Existing snapshot - re-queue
                    try:
                        snapshot = cli_action_record(Snapshot, id=record_id)
                    except Snapshot.DoesNotExist:
                        if cli_user_is_restricted():
                            continue
                        snapshot = Snapshot.from_json(record, overrides={"created_by_id": created_by_id})
                else:
                    if not cli_can_create_record(Snapshot, record):
                        continue
                    snapshot = Snapshot.from_json(record, overrides={"created_by_id": created_by_id})

                if snapshot:
                    # A Snapshot requests the full capture. Clear the old seal
                    # time so the uploader can publish this attempt's rewrites.
                    if not snapshot.queue_for_extraction(overwrite=True):
                        raise click.ClickException(f"Snapshot {snapshot.id} changed before it could be queued.")
                    snapshot_ids_by_crawl[str(snapshot.crawl_id)].add(str(snapshot.id))
                    output_records.append(snapshot.to_json())
                    queued_count += 1

            elif record_type == TYPE_ARCHIVERESULT:
                snapshot_id = str(record.get("snapshot_id") or "")
                plugin_name = str(record.get("plugin") or "")
                archiveresult = None
                if not snapshot_id and record_id:
                    archiveresult = (
                        cli_queryset(ArchiveResult).filter(_uuid_ref_query("id", str(record_id))).select_related("snapshot").first()
                    )
                    if archiveresult:
                        snapshot_id = str(archiveresult.snapshot_id)
                        plugin_name = plugin_name or archiveresult.plugin
                snapshot = cli_action_record(Snapshot, id=snapshot_id) if snapshot_id else None

                if snapshot:
                    plugins_by_snapshot[snapshot].add(plugin_name.strip())
                    output_records.append(archiveresult.to_json() if archiveresult else record)
                    queued_count += 1

            elif record_type in {TYPE_BINARYREQUEST, TYPE_BINARY}:
                require_cli_superuser()
                if record_id:
                    try:
                        binary = Binary.objects.get(id=record_id)
                    except Binary.DoesNotExist:
                        binary = Binary.from_json(record)
                else:
                    binary = Binary.from_json(record)

                if binary:
                    binary.retry_at = timezone.now()
                    if binary.status != Binary.StatusChoices.INSTALLED:
                        binary.status = Binary.StatusChoices.QUEUED
                    binary.save()
                    binary_ids.append(str(binary.id))
                    output_records.append(binary.to_json())
                    queued_count += 1

            else:
                # Unknown type - pass through
                output_records.append(record)

        except Snapshot.DoesNotExist:
            continue
        except click.ClickException:
            raise
        except Exception as e:
            logger.exception("Error processing record: %s", e)
            continue

    # A replacement worker needs the same plugins for each snapshot. Merge
    # before scheduling so a full Snapshot wins in either input order.
    for snapshot, plugins in plugins_by_snapshot.items():
        crawl_id, snapshot_id = str(snapshot.crawl_id), str(snapshot.id)
        if snapshot_id in snapshot_ids_by_crawl.get(crawl_id, ()):
            continue
        # An unnamed result alone requests the configured capture.
        plugins.discard("")
        try:
            queued = snapshot.schedule_plugin_run(plugins) if plugins else snapshot.queue_for_extraction(overwrite=True)
        except (Snapshot.DoesNotExist, RuntimeError) as error:
            raise click.ClickException(f"Could not queue snapshot {snapshot_id}: {error}") from error
        if not queued:
            raise click.ClickException(f"Snapshot {snapshot_id} changed before it could be queued.")
        snapshot_ids_by_crawl[crawl_id].add(snapshot_id)

    # Output all processed records (for chaining)
    if not is_tty:
        for rec in output_records:
            write_record(rec)

    if queued_count == 0:
        logger.info("No records to process")
        return 0

    logger.info("Processing %s records...", queued_count)

    for binary_id in binary_ids:
        run_binary(binary_id)

    from archivebox.crawls.affinity import matches_current_machine

    targeted_crawl_ids = full_crawl_ids | set(snapshot_ids_by_crawl)
    if targeted_crawl_ids:
        for crawl_id in sorted(targeted_crawl_ids):
            try:
                crawl = Crawl.objects.get(id=crawl_id)
            except Crawl.DoesNotExist:
                continue
            if not matches_current_machine((crawl.config or {}).get("CRAWL_AFFINITY")):
                logger.info("Leaving crawl %s queued for a matching runner", crawl_id)
                continue
            if not crawl.claim_processing_lock(lock_seconds=10):
                logger.info("Crawl %s is already owned by another runner", crawl_id)
                return 1
            with foreground_shutdown_signals(), foreground_parent_watchdog():
                run_crawl(
                    crawl_id,
                    snapshot_ids=None if crawl_id in full_crawl_ids else sorted(snapshot_ids_by_crawl[crawl_id]),
                )
    return 0


def run_runner(
    daemon: bool = False,
    crawl_id: str | None = None,
    maintenance_only: bool = False,
) -> int:
    """
    Run the background runner loop.

    Args:
        daemon: Run forever (don't exit when idle)

    Returns exit code (0 = success, 1 = error).
    """
    from django.db import OperationalError, connections

    from archivebox.config import CONSTANTS
    from django_supervisord_takeover.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals
    from archivebox.machine.models import Machine, Process
    from archivebox.core.takeover_util import runner_gate, foreground_runner
    from archivebox.core.recovery_util import is_postgres_disconnect, recover_orchestrator_state
    from archivebox.workers.runner import run_pending_crawls
    from archivebox.crawls.locks import renew_queued_crawls

    Machine.current()
    current = Process.current()
    if daemon and maintenance_only:
        # Only the capture runner enters the single-runner gate, recovers
        # crawls and renews their leases. Maintenance uses the individual
        # job claims and crawl locks and has its own supervised lifetime.
        current.mark_running(process_type=Process.TypeChoices.WORKER, worker_type="worker_maintenance", pwd=CONSTANTS.DATA_DIR)
        try:
            return run_pending_crawls(daemon=True, maintenance_only=True)
        finally:
            current.mark_exited()
    root_command = current.root
    foreground_runner_command = None
    if daemon and root_command.process_type in (
        Process.TypeChoices.SERVER,
        Process.TypeChoices.ADD,
        Process.TypeChoices.UPDATE,
    ):
        # Server-owned daemon runners are persistent supervisor workers, but
        # foreground add/update commands are allowed to borrow runner/plugin
        # leadership without taking down Daphne. Waiting here keeps the worker
        # on the normal runner path while preventing a server restart loop from
        # immediately stealing the single-runner gate back from the newer CLI.
        foreground_runner_command = root_command
        foreground_runner().standby(root_command)
    if not runner_gate().enter_single_runner_gate(current):
        current.mark_exited()
        return 0

    recover_orchestrator_state(include_plugins=crawl_id is None, crawl_id=crawl_id)
    if crawl_id:
        from django.utils import timezone
        from archivebox.crawls.models import Crawl

        from archivebox.crawls.affinity import matches_current_machine
        from archivebox.crawls.locks import owned_crawl_ids

        requested = cli_queryset(Crawl, "change").filter(id=crawl_id, status__in=Crawl.RUNNABLE_STATES)
        requested = requested.exclude(pk__in=owned_crawl_ids())
        now = timezone.now()
        # Local takeover cannot displace a process on another machine.
        crawl = requested.only("retry_at", "config").first()
        if crawl is not None and matches_current_machine((crawl.config or {}).get("CRAWL_AFFINITY")):
            requested.filter(pk=crawl.pk, retry_at=crawl.retry_at).update(retry_at=now, modified_at=now)
    # Interactivity follows terminal ownership, not the spelling of the command.
    # A supervised add worker has pipes and receives terminal intent/answers from
    # its parent; direct run owns the terminal itself. Daemons and redirected
    # commands must never wait for a person who cannot answer their prompt.
    # Trust the explicit terminal-owner flag, not Process.root: when add borrows
    # a server-owned supervisord, its worker's OS ancestry still leads to server.
    # Gating on root=ADD silently made the first Ctrl+C abort after takeover.
    interactive_interrupts = not daemon and (
        (sys.stdin.isatty() and (sys.stdout.isatty() or sys.stderr.isatty())) or os.environ.get("ARCHIVEBOX_INTERACTIVE_INTERRUPTS") == "1"
    )
    if daemon:
        os.environ[RUNNER_DAEMON_ENV] = "1"

    shutdown_state = None
    exit_code = 1
    try:
        with (
            foreground_shutdown_signals(
                on_signal=_exit_daemon_runner_on_signal if daemon else None,
                raise_on_first_signal=not daemon,
            ) as shutdown_state,
            foreground_parent_watchdog(enabled=not daemon),
            renew_queued_crawls(current),
        ):
            exit_code = 0
            reconnecting = False
            while True:
                try:
                    if reconnecting:
                        # The previous attempt has unwound. Its release may have
                        # failed too, or a peer may have retired our expired claim.
                        # Only clear this PID's claim and re-enter normal election.
                        Process.objects.filter(pk=current.pk).update(env=current.env, retry_at=None, ended_at=None, exit_code=None)
                        if not runner_gate().enter_single_runner_gate(current):
                            break
                        recover_orchestrator_state(crawl_id=crawl_id)
                        reconnecting = False
                    run_pending_crawls(
                        daemon=daemon,
                        crawl_id=crawl_id,
                        maintenance_only=maintenance_only,
                        interactive_interrupts=interactive_interrupts,
                        foreground_runner_command=foreground_runner_command,
                    )
                    break
                except OperationalError as error:
                    # libpq selects a writable host on connect. Return to queue
                    # selection after failover, never replay an interrupted SQL
                    # statement or hide errors on a working connection.
                    from asgiref.sync import sync_to_async

                    if not is_postgres_disconnect(error):
                        raise
                    if not reconnecting:
                        logger.exception("PostgreSQL disconnected, reconnecting the runner")
                    connections.close_all()
                    # Django's async ORM reuses a separate thread across crawls.
                    asyncio.run(sync_to_async(connections.close_all, thread_sensitive=True)())
                    reconnecting = True
                    time.sleep(2)
                except Exception as e:
                    # Resolve the capture exception only after work has failed;
                    # importing its service eagerly builds the capture event bus
                    # even when this scheduler has no work. Other failures retain
                    # the outer command's normal error/shutdown handling.
                    from abx_dl.services.crawl_lifecycle_service import SnapshotAttemptError

                    if not isinstance(e, SnapshotAttemptError) or (daemon and crawl_id is not None):
                        raise
                    # A scoped worker reports failure to its caller. The collection
                    # daemon also owns unrelated crawl threads: exiting here would
                    # abandon their hooks and profiles over an already sealed attempt.
                    logger.exception("Runner error: %s: %s", type(e).__name__, e)
                    exit_code = 1
        if daemon and shutdown_state.signal_name:
            exit_code = 128 + signal.Signals[shutdown_state.signal_name].value
        return exit_code
    except KeyboardInterrupt:
        if daemon and shutdown_state and shutdown_state.signal_name:
            exit_code = 128 + signal.Signals[shutdown_state.signal_name].value
        else:
            exit_code = 130
        return exit_code
    except asyncio.CancelledError as e:
        if daemon and shutdown_state and shutdown_state.signal_name:
            exit_code = 128 + signal.Signals[shutdown_state.signal_name].value
            return exit_code
        if daemon:
            logger.exception("Runner cancelled unexpectedly: %s: %s", type(e).__name__, e)
            exit_code = 1
            return 1
        exit_code = 0
        return exit_code
    except Exception as e:
        logger.exception("Runner error: %s: %s", type(e).__name__, e)
        exit_code = 1
        return 1
    finally:
        current.refresh_from_db()
        if current.status != Process.StatusChoices.EXITED:
            current.mark_exited(exit_code=exit_code)


@click.command()
@click.option("--daemon", "-d", is_flag=True, help="Run forever (don't exit on idle)")
@click.option("--crawl-id", help="Run the crawl runner for a specific crawl only")
@click.option("--snapshot-id", help="Run one snapshot through its crawl")
@click.option("--binary-id", help="Run one queued binary install directly on the bus")
@click.option("--maintenance-only", is_flag=True, help="Only process sealed Snapshot maintenance")
@click.option("--no-stdin", is_flag=True, hidden=True, help="Run the scheduler even when stdin is not a TTY")
def main(
    daemon: bool,
    crawl_id: str,
    snapshot_id: str,
    binary_id: str,
    maintenance_only: bool,
    no_stdin: bool,
):
    """
    Process queued work.

    Modes:
    - No args + stdin piped: Process piped JSONL records
    - No args + TTY: Run the crawl runner for all work
    - --crawl-id: Run the crawl runner for that crawl only
    - --snapshot-id: Run one snapshot through its crawl only
    - --binary-id: Run one queued binary install directly on the bus
    """
    from django_supervisord_takeover.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals

    if cli_user_is_restricted():
        from archivebox.core.models import Snapshot
        from archivebox.crawls.models import Crawl

        # Check the target before claiming the global runner or doing recovery.
        if binary_id or maintenance_only or daemon or (not snapshot_id and not crawl_id and (no_stdin or sys.stdin.isatty())):
            require_cli_superuser()
        try:
            if snapshot_id and cli_action_record(Snapshot, pk=snapshot_id) is None:
                return
            if crawl_id and cli_action_record(Crawl, pk=crawl_id) is None:
                return
        except (Snapshot.DoesNotExist, Crawl.DoesNotExist) as error:
            raise click.ClickException("Run target not found.") from error

    if daemon and not snapshot_id and not binary_id and not crawl_id:
        try:
            os.environ[RUNNER_DAEMON_ENV] = "1"
            with (
                foreground_shutdown_signals(
                    on_signal=_exit_daemon_runner_on_signal,
                    raise_on_first_signal=False,
                ),
                foreground_parent_watchdog(enabled=False),
            ):
                sys.exit(run_runner(daemon=True, maintenance_only=maintenance_only))
        except KeyboardInterrupt:
            sys.exit(130)

    with foreground_shutdown_signals(), foreground_parent_watchdog(enabled=not daemon):
        if snapshot_id:
            sys.exit(run_snapshot_worker(snapshot_id, daemon=daemon))

        if binary_id:
            try:
                from archivebox.services.binary_service import run_binary

                run_binary(binary_id)
                sys.exit(0)
            except KeyboardInterrupt:
                sys.exit(0)
            except Exception as e:
                logger.exception("Runner error: %s: %s", type(e).__name__, e)
                sys.exit(1)

        if crawl_id:
            sys.exit(
                run_runner(
                    daemon=daemon,
                    crawl_id=crawl_id,
                    maintenance_only=maintenance_only,
                ),
            )

        if maintenance_only:
            sys.exit(run_runner(daemon=daemon, maintenance_only=True))

        if not no_stdin and not sys.stdin.isatty():
            sys.exit(process_stdin_records())
        else:
            sys.exit(run_runner(daemon=daemon, maintenance_only=maintenance_only))


def run_snapshot_worker(snapshot_id: str, *, daemon: bool = False) -> int:
    from archivebox.core.takeover_util import runner_gate
    from django_supervisord_takeover.shutdown_util import foreground_parent_watchdog, foreground_shutdown_signals
    from archivebox.machine.models import Process
    from archivebox.core.models import Snapshot
    from archivebox.workers.runner import run_due_snapshot
    from archivebox.crawls.affinity import matches_current_machine
    from django.utils import timezone

    current = Process.current()
    if not runner_gate().enter_single_runner_gate(current):
        current.mark_exited()
        return 0

    snapshot = None
    exit_code = 1
    interactive_interrupts = not daemon and sys.stdin.isatty() and (sys.stdout.isatty() or sys.stderr.isatty())
    try:
        with foreground_shutdown_signals(), foreground_parent_watchdog():
            for _ in range(10):
                snapshot = cli_queryset(Snapshot, "change").select_related("crawl").get(id=snapshot_id)
                if not matches_current_machine((snapshot.crawl.config or {}).get("CRAWL_AFFINITY")):
                    break
                if snapshot.retry_at is None:
                    snapshot.update_and_requeue(retry_at=timezone.now())
                elif snapshot.retry_at > timezone.now():
                    break
                if not run_due_snapshot(snapshot, lock_seconds=60, interactive_interrupts=interactive_interrupts):
                    break
        exit_code = 0
        return exit_code
    except KeyboardInterrupt:
        try:
            if snapshot is not None:
                snapshot.refresh_from_db()
            else:
                snapshot = cli_queryset(Snapshot, "change").filter(id=snapshot_id).first()
            if snapshot is not None and snapshot.status != Snapshot.StatusChoices.SEALED:
                snapshot.update_and_requeue(retry_at=timezone.now())
        except Exception:
            pass
        exit_code = 130
        return exit_code
    except Exception as e:
        logger.exception("Runner error: %s: %s", type(e).__name__, e)
        return 1
    finally:
        current.refresh_from_db()
        if current.status != Process.StatusChoices.EXITED:
            current.mark_exited(exit_code=exit_code)


if __name__ == "__main__":
    main()
