import os
import signal
import subprocess
import sys
import textwrap

import pytest

from django_supervisord_takeover.shutdown_util import foreground_shutdown_signals
from django_supervisord_takeover.shutdown_util import raise_if_shutdown_requested
from archivebox.misc.checks import _migration_interrupt_message
from archivebox.misc.checks import is_archivebox_source_root


def test_writable_directory_probe_preserves_existing_files(tmp_path):
    from archivebox.config.paths import dir_is_writable

    existing = tmp_path / ".permissions_test"
    existing.write_text("existing collection data")
    assert dir_is_writable(tmp_path)
    assert existing.read_text() == "existing collection data"


def test_concurrent_writable_directory_probes_do_not_remove_each_others_files(tmp_path):
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from archivebox.config.paths import dir_is_writable

        directory = Path(sys.argv[1])
        for _ in range(256):
            assert dir_is_writable(directory), 'Concurrent writable-directory probe failed'
        """,
    )
    processes = [
        subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    results = [(process, process.communicate(timeout=30)) for process in processes]
    for process, (stdout, stderr) in results:
        assert process.returncode == 0, (stdout, stderr)
    assert list(tmp_path.iterdir()) == []


def test_migration_interrupt_message_prints_resume_command_and_atomic_safety():
    message = _migration_interrupt_message()

    assert "Migration interrupted." in message
    assert "Database migrations are atomic" in message
    assert "no data loss has occurred" in message
    assert "archivebox init" in message


def test_migration_interrupt_message_before_apply_says_no_changes_applied():
    message = _migration_interrupt_message(before_apply=True)

    assert "cancelled before any changes were applied" in message
    assert "archivebox init" in message


def test_source_root_check_treats_inaccessible_probe_paths_as_not_source_root(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'not-archivebox'\n")
    archivebox_dir = tmp_path / "archivebox"
    archivebox_dir.mkdir()
    archivebox_dir.chmod(0)
    try:
        assert is_archivebox_source_root(tmp_path) is False
    finally:
        archivebox_dir.chmod(0o700)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_migration_interrupt_handler_exits_for_sigint_and_sigterm(sig):
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                """
                import sys

                from archivebox.misc.checks import _exit_on_migration_interrupt

                with _exit_on_migration_interrupt():
                    print("READY", flush=True)
                    sys.stdin.read(1)
                """,
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    ) as process:
        try:
            assert process.stdout is not None
            assert process.stdout.readline() == "READY\n"

            # A signal may reach CPython just before the blocking syscall.
            # Closing stdin in communicate also releases that wait; EOF alone
            # returns normally, so only the real handler can pass the assertion.
            process.send_signal(sig)
            stdout, stderr = process.communicate(timeout=30)
            assert process.returncode == 130, (stdout, stderr)
        finally:
            if process.poll() is None:
                process.kill()


def test_nested_foreground_signal_state_propagates_to_outer_context():
    with foreground_shutdown_signals(first_signal_message=None) as outer_state:
        try:
            with foreground_shutdown_signals(first_signal_message=None):
                os.kill(os.getpid(), signal.SIGTERM)
        except KeyboardInterrupt:
            pass

        assert outer_state.signal_name == "SIGTERM"
        with pytest.raises(KeyboardInterrupt):
            raise_if_shutdown_requested()
