"""Real foreground runner logs use stderr, with Rich only on a terminal."""

from archivebox.tests import require
import errno
import json
import os
import pty
import re
import select
import sqlite3
import subprocess
import termios
import time

import pytest

from archivebox.tests.conftest import cli_env, run_archivebox_cmd, stop_archivebox_process


@pytest.mark.parametrize("terminal", [False, True])
def test_runner_lifecycle_uses_terminal_aware_logging(initialized_archive, terminal):
    url = "https://example.com/" + "complete-unwrapped-path-" * 18
    env = cli_env(live=True, PLUGINS="hashes", USE_COLOR="True", TERM="xterm-256color")
    created = run_archivebox_cmd(["crawl", "create", url], cwd=initialized_archive, env=env)
    assert created.returncode == 0, created.stdout + created.stderr
    master = slave = None
    process = None
    output = bytearray()
    try:
        if terminal:
            master, slave = pty.openpty()
            termios.tcsetwinsize(slave, (40, 100))
        with (initialized_archive / "runner-stdout.txt").open("w+") as stdout:
            process = run_archivebox_cmd(
                ["run", "--no-stdin"],
                cwd=initialized_archive,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=slave if terminal else subprocess.PIPE,
                wait=False,
            )
            if terminal:
                assert slave is not None
                os.close(slave)
                slave = None
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if select.select([require(master)], [], [], 0.1)[0]:
                        try:
                            assert master is not None
                            chunk = os.read(master, 65536)
                        except OSError as error:
                            if error.errno == errno.EIO:
                                break
                            raise
                        if not chunk:
                            break
                        output.extend(chunk)
                    elif process.poll() is not None:
                        break
                process.wait(timeout=5)
                stderr = output.decode()
            else:
                _, stderr = process.communicate(timeout=60)
            assert process.returncode == 0, stderr
            stdout.seek(0)
            assert "[Crawl#" not in stdout.read()
        assert "archivebox.workers.runner" in stderr
        assert "[Crawl#" in re.sub(r"\x1b\[[0-9;]*m", "", stderr)
        if terminal:
            assert "\x1b[" in stderr
        else:
            assert "\x1b[" not in stderr
            assert any(url in line for line in stderr.splitlines()), stderr
            assert sum("[Crawl#" in line and "[STARTED]" in line for line in stderr.splitlines()) == 1
        persisted = (initialized_archive / "logs" / "errors.log").read_text()
        assert url in persisted
        assert "[STARTED]" in persisted
        with sqlite3.connect(initialized_archive / "index.sqlite3") as database:
            assert database.execute("SELECT status, downloaded_at IS NOT NULL FROM core_snapshot").fetchall() == [("sealed", 1)]
            assert database.execute("SELECT status FROM core_archiveresult WHERE plugin = 'hashes'").fetchall() == [("succeeded",)]
        assert "\x1b[" not in persisted
    finally:
        if process is not None:
            stop_archivebox_process(process)
        for fd in (master, slave):
            if fd is not None:
                os.close(fd)


def test_outbound_http_logs_leave_json_stdout_and_full_plain_stderr(initialized_archive, recursive_test_site):
    url = recursive_test_site["root_url"] + "?trace=" + "complete-unwrapped-path-" * 18
    result = run_archivebox_cmd(
        [
            "manage",
            "shell",
            "--no-imports",
            "-c",
            f"import httpx, json; response = httpx.get({url!r}); print(json.dumps({{'status': response.status_code}}))",
        ],
        cwd=initialized_archive,
        env=cli_env(live=True, USE_COLOR="True"),
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": 404}
    assert "\x1b[" not in result.stderr
    assert sum(url in line for line in result.stderr.splitlines()) == 1, result.stderr
    assert "HTTP Request:" in result.stderr


@pytest.mark.parametrize("failure", ["open", "full"] if os.path.exists("/dev/full") else ["open"])
def test_unwritable_error_log_does_not_prevent_startup(initialized_archive, failure):
    log = initialized_archive / "logs" / "errors.log"
    log.unlink(missing_ok=True)
    if failure == "open":
        log.mkdir()
    else:
        # The kernel accepts the open and fails the buffered write with ENOSPC.
        log.symlink_to("/dev/full")

    result = run_archivebox_cmd(["status"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    assert "index" in result.stdout.lower()
    assert "errors.log" in result.stderr
    assert "Traceback" not in result.stderr

    if failure == "open":
        log.rmdir()
    else:
        log.unlink()
    resumed = run_archivebox_cmd(["status"], cwd=initialized_archive)
    assert resumed.returncode == 0, resumed.stderr
    assert "status" in log.read_text()


def test_server_survives_unavailable_logs(initialized_archive, archivebox_daemon_server):
    from urllib.request import urlopen

    logs = initialized_archive / "logs"
    logs.rename(initialized_archive / "old-logs")
    logs.write_text("unavailable")
    server = archivebox_daemon_server(PLUGINS="hashes", WEB_CONCURRENCY="1")
    with urlopen(f"http://127.0.0.1:{server.port}/health/", timeout=5) as response:
        assert response.status == 200
        assert response.read().strip() == b"OK"
    assert logs.read_text() == "unavailable"
    # The usual wait_for_workers reads supervisord.log. Check the live
    # processes directly when the entire log directory is unavailable.
    workers = server.worker_state()
    for name in ("worker_uvicorn", "worker_runner"):
        assert workers[name]["statename"] == "RUNNING", workers


def test_worker_detail_after_log_rotation(initialized_archive, archivebox_daemon_server):
    from archivebox.tests.conftest import create_admin_and_token, localhost_session

    create_admin_and_token(initialized_archive)
    server = archivebox_daemon_server(PLUGINS="hashes", WEB_CONCURRENCY="1")
    base = f"http://localhost:{server.port}"
    with localhost_session() as session:
        login = session.get(f"{base}/admin/login/", timeout=10)
        login.raise_for_status()
        token = require(re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', login.text))[1]
        session.post(
            login.url,
            data={"csrfmiddlewaretoken": token, "username": "apitestadmin", "password": "testpass123"},
            headers={"Referer": login.url},
            timeout=15,
        ).raise_for_status()
        log = initialized_archive / "logs/supervisord.log"
        log.rename(log.with_suffix(".log.1"))
        log.touch()
        response = session.get(f"{base}/admin/environment/workers/supervisord/", allow_redirects=False, timeout=15)
        assert response.status_code == 200
        assert "supervisord" in response.text and "Uptime" in response.text
