# ci-workers: 1
# Each lifecycle test starts a real server and runner; competing collections
# can correctly defer resumed captures under the shared host pressure guard.
"""
Tests for archivebox server command.
Verify server can start (basic smoke tests only, no full server testing).
"""

from archivebox.tests import require
import json
import os
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import requests
from datetime import datetime
from ipaddress import IPv6Address
from pathlib import Path
from types import SimpleNamespace

import pytest

from archivebox.tests.conftest import (
    _run_archivebox_manage_shell,
    _wait_for_archivebox_workers,
    assert_no_processes_for_data_dir,
    assert_port_open,
    cli_env,
    find_process,
    get_free_port,
    get_http_response,
    kill_processes_for_data_dir,
    pid_is_alive,
    resolve_abxpkg_binary_env,
    run_archivebox_cmd,
    start_archivebox_server,
    stop_archivebox_process,
    wait_for_log,
    wait_for_log_count,
    wait_for_pid_to_disappear,
)


def _resolve_sonic_env(data_dir: Path) -> dict[str, str]:
    from abx_plugins import get_plugins_dir

    lib_dir = data_dir / "lib"
    install_result = run_archivebox_cmd(
        ["install", "search_backend_sonic"],
        cwd=data_dir,
        env={"ABXPKG_LIB_DIR": str(lib_dir)},
        default_cli_env=True,
    )
    assert install_result.returncode == 0, install_result.stderr or install_result.stdout
    config = Path(get_plugins_dir()) / "search_backend_sonic" / "config.json"
    resolved = resolve_abxpkg_binary_env(lib_dir, deps_from=config)
    assert Path(resolved["SONIC_BINARY"]).is_file()
    return resolved


def test_worker_log_tail_follows_renamed_log_after_gap(tmp_path, capsys):
    from django_supervisord_takeover.supervisord_util import tail_multiple_worker_logs

    log_path = tmp_path / "worker_uvicorn.log"
    rotated = log_path.with_suffix(".log.1")
    log_path.write_text("history-not-tailed\n")
    poll = 0

    def keep_running():
        nonlocal poll
        poll += 1
        if poll == 1:
            # The follower has already opened the original file at EOF.
            with log_path.open("a") as writer:
                writer.write("old-before-rename\n")
                writer.flush()
                log_path.rename(rotated)
                writer.write("old-after-rename\n")
            return True
        if poll == 2:
            assert not log_path.exists()
            assert capsys.readouterr().err.splitlines() == ["old-before-rename", "old-after-rename"]
            log_path.write_text("replacement-first\nreplacement-second\n")
            return True
        return False

    assert tail_multiple_worker_logs([str(log_path)], keep_running=keep_running, data_dir=tmp_path) == "transferred"
    assert capsys.readouterr().err.splitlines() == ["replacement-first", "replacement-second"]


def test_worker_log_tail_survives_failed_stderr(tmp_path):
    from contextlib import redirect_stderr
    from io import FileIO, TextIOWrapper

    from django_supervisord_takeover.supervisord_util import tail_multiple_worker_logs

    log_path = tmp_path / "worker_uvicorn.log"
    log_path.touch()

    def keep_running():
        if log_path.stat().st_size:
            return False
        log_path.write_text("worker started\n")
        return True

    # Use a real failed write even on macOS, which has no /dev/full.
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with TextIOWrapper(FileIO(write_fd, "w"), write_through=True) as output, redirect_stderr(output):
        assert tail_multiple_worker_logs([str(log_path)], keep_running=keep_running, data_dir=tmp_path) == "transferred"


def test_server_auth_secret_and_cookie_settings_are_restart_stable(tmp_path):
    """Admin sessions must survive `archivebox server` restarts for a collection."""
    from archivebox.config.collection import write_config_file

    (tmp_path / ".archivebox_id").write_text("testcoll")
    first_env = os.environ.copy()
    first_env["BASE_URL"] = "http://archivebox.localhost:9292"

    first = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os;"
                "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings');"
                "import django;"
                "django.setup();"
                "from django.conf import settings;"
                "print(settings.SECRET_KEY);"
                "print(settings.SESSION_ENGINE);"
                "print(settings.SESSION_COOKIE_NAME);"
                "print(settings.SESSION_COOKIE_DOMAIN);"
                "print(settings.SESSION_COOKIE_SECURE);"
                "print(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env=first_env,
    )
    first_lines = first.stdout.strip().splitlines()
    assert first_lines[0], first.stderr

    # Simulate the next `archivebox server` process, reading only persisted
    # collection config. If SECRET_KEY falls back to the random default_factory
    # here, Django will reject existing signed session cookies after restart.
    write_config_file({"BASE_URL": "http://archivebox.localhost:9292"})
    second_env = os.environ.copy()
    second_env.pop("BASE_URL", None)
    second = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os;"
                "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'archivebox.core.settings');"
                "import django;"
                "django.setup();"
                "from django.conf import settings;"
                "print(settings.SECRET_KEY);"
                "print(settings.SESSION_ENGINE);"
                "print(settings.SESSION_COOKIE_NAME);"
                "print(settings.SESSION_COOKIE_DOMAIN);"
                "print(settings.SESSION_COOKIE_SECURE);"
                "print(settings.SESSION_EXPIRE_AT_BROWSER_CLOSE)"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env=second_env,
    )

    assert second.stdout.strip().splitlines() == first_lines
    assert first_lines[1] == "django.contrib.sessions.backends.db"
    assert first_lines[2].startswith("archivebox_sessionid_")
    assert first_lines[3:] == ["None", "False", "False"]


@pytest.mark.parametrize(
    "base_url, secure",
    [
        ("https://archive.example.com", True),
        ("", False),
    ],
)
def test_base_url_controls_secure_cookies(tmp_path, base_url, secure):
    (tmp_path / ".archivebox_id").write_text("testcoll")
    env = os.environ.copy()
    env["BASE_URL"] = base_url
    env["DJANGO_SETTINGS_MODULE"] = "archivebox.core.settings"
    repo_root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = f"{repo_root}{os.pathsep}{env.get('PYTHONPATH', '')}"

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import django, json;"
                "django.setup();"
                "from django.conf import settings;"
                "print(json.dumps({"
                "'csrf_secure': settings.CSRF_COOKIE_SECURE,"
                "'session_secure': settings.SESSION_COOKIE_SECURE,"
                "'proxy_ssl_header': settings.SECURE_PROXY_SSL_HEADER,"
                "}))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        cwd=tmp_path,
    )

    assert json.loads(result.stdout) == {
        "csrf_secure": secure,
        "session_secure": secure,
        "proxy_ssl_header": ["HTTP_X_FORWARDED_PROTO", "https"],
    }


def test_sqlite_connections_use_explicit_busy_timeout():
    from archivebox.core.settings import SQLITE_CONNECTION_OPTIONS

    assert isinstance(SQLITE_CONNECTION_OPTIONS["OPTIONS"], dict)
    assert isinstance(SQLITE_CONNECTION_OPTIONS["OPTIONS"]["init_command"], str)
    assert SQLITE_CONNECTION_OPTIONS["OPTIONS"]["timeout"] == 30.0
    assert "PRAGMA busy_timeout = 30000;" in SQLITE_CONNECTION_OPTIONS["OPTIONS"]["init_command"]
    assert "PRAGMA journal_mode = WAL;" in SQLITE_CONNECTION_OPTIONS["OPTIONS"]["init_command"]


def test_sqlite_add_commits_while_read_cursor_is_open(tmp_path):
    """A real read snapshot must not hold up a new public CLI submission."""
    import sqlite3

    env = {"SQLITE_JOURNAL_MODE": "WAL"}
    initialized = run_archivebox_cmd(["init", "--quick"], cwd=tmp_path, env=env, timeout=90)
    assert initialized.returncode == 0, initialized.stderr or initialized.stdout
    for url in ("https://example.com/read-one", "https://example.com/read-two"):
        initial = run_archivebox_cmd(["add", "--index-only", url], cwd=tmp_path, env=env, timeout=90)
        assert initial.returncode == 0, initial.stderr or initial.stdout

    reader = sqlite3.connect(f"file:{tmp_path / 'index.sqlite3'}?mode=ro", uri=True)
    try:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        cursor = reader.execute("SELECT urls FROM crawls_crawl ORDER BY urls")
        first = cursor.fetchone()
        assert first == ("https://example.com/read-one",)
        # Do not exhaust/close the actual cursor until add commits. This is the
        # contention that rollback journaling turns into seconds of waiting.
        added = run_archivebox_cmd(
            ["add", "--index-only", "https://example.com/write-during-read"],
            cwd=tmp_path,
            env=env,
            timeout=30,
        )
        assert added.returncode == 0, added.stderr or added.stdout
        assert cursor.fetchall() == [("https://example.com/read-two",)]
        cursor.close()
        assert reader.execute("SELECT urls FROM crawls_crawl WHERE urls = ?", ("https://example.com/write-during-read",)).fetchone()
    finally:
        reader.close()


def test_docker_postgres_ignores_irrelevant_sqlite_wal_override(tmp_path):
    """SQLite filesystem constraints must not reject PostgreSQL.

    Operators can switch an existing deployment to PostgreSQL while an old
    SQLITE_JOURNAL_MODE setting remains in ArchiveBox.conf or the environment.
    PostgreSQL never consumes that SQLite pragma, so rejecting the otherwise
    valid configuration would prevent ArchiveBox from starting without making
    any database safer.
    """
    env = os.environ.copy()
    env["IN_DOCKER"] = "True"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from archivebox.config.common import DatabaseConfig;"
                "config=DatabaseConfig(DATABASE_ENGINE='postgres',SQLITE_JOURNAL_MODE='WAL');"
                "print(config.DATABASE_ENGINE)"
            ),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "postgres"


def test_server_shows_usage_info(initialized_archive):
    """Test that server command shows usage or starts."""

    # Just check that the command is recognized
    # We won't actually start a full server in tests
    result = run_archivebox_cmd(
        ["server", "--help"],
        timeout=10,
    )

    assert result.returncode == 0
    assert "server" in result.stdout.lower() or "http" in result.stdout.lower()


def test_server_help_lists_runtime_options(initialized_archive):
    """Test that server help exposes the current runtime options."""

    # Check init flag is recognized
    result = run_archivebox_cmd(
        ["server", "--help"],
        timeout=10,
    )

    assert result.returncode == 0
    assert "--daemonize" in result.stdout
    assert "--reload" in result.stdout
    assert "--web-only" in result.stdout


def test_web_only_starts_just_http(archivebox_daemon_server):
    # An enabled search backend must still be usable as a client without
    # starting a second index or a runner on this machine.
    server = archivebox_daemon_server("--web-only", SEARCH_BACKEND_SONIC_ENABLED="True")
    state = server.wait_for_workers(("worker_uvicorn",))
    assert state["worker_uvicorn"]["statename"] == "RUNNING", state
    assert state["worker_runner"] is None, state
    assert state["worker_maintenance"] is None, state
    assert state["worker_sonic"] is None, state


@pytest.mark.parametrize("host,family", [("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)])
def test_server_port_probe_uses_address_family(host, family):
    from django_supervisord_takeover.supervisord_util import is_port_in_use

    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.bind((host, 0))
        port = listener.getsockname()[1]
        listener.listen()
        assert is_port_in_use(host, port)
    assert not is_port_in_use(host, port)


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "bind_source,flags,bind_host",
    [
        ("environment", [], "::1"),
        ("argument", [], "::1"),
        ("environment", ["--daemonize"], "::1"),
        ("argument", ["--debug"], "::1"),
        ("environment", ["--reload"], "::1"),
        ("environment", [], "::"),
        ("environment", [], "::0"),
        ("argument", [], "0:0:0:0:0:0:0:0"),
        ("argument", ["--debug"], "::"),
    ],
)
def test_server_serves_http_over_ipv6(initialized_archive, bind_source, flags, bind_host):
    port = get_free_port(bind_host=bind_host)
    bind_addr = f"[{bind_host}]:{port}"
    env = cli_env(live=True, BASE_URL="", BIND_ADDR=bind_addr if bind_source == "environment" else "127.0.0.1:5797")
    args = ["server", *flags] + ([bind_addr] if bind_source == "argument" else [])
    log_path = initialized_archive / "server-ipv6.log"
    with log_path.open("w") as log:
        process = run_archivebox_cmd(
            args,
            cwd=initialized_archive,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            wait=False,
            start_new_session=True,
        )
    try:
        if "--debug" in flags or "--reload" in flags:
            wait_for_log(initialized_archive / "logs/worker_runserver.log", "Listening on TCP", timeout=30)
        else:
            # The Uvicorn parent binds before a worker can serve the queued
            # connection. Measure the IPv6 request after ASGI startup.
            wait_for_log(initialized_archive / "logs/worker_uvicorn.log", "Application startup complete.", timeout=30)
        with requests.Session() as session:
            session.trust_env = False
            response = session.get(f"http://[::1]:{port}/health/", timeout=5)
            if IPv6Address(bind_host).is_unspecified:
                ipv4_response = session.get(f"http://127.0.0.1:{port}/health/", timeout=5)
                assert ipv4_response.status_code == 200, ipv4_response.text
                assert ipv4_response.headers["X-ArchiveBox-Health"] == "OK"
        assert response.status_code == 200, response.text
        assert response.headers["X-ArchiveBox-Health"] == "OK"
        server_log = initialized_archive / "logs/server.log" if "--daemonize" in flags else log_path
        assert f"http://[{IPv6Address(bind_host).compressed}]:{port}" in server_log.read_text()
        if "--daemonize" in flags:
            assert process.wait(timeout=10) == 0
        else:
            assert process.poll() is None
    finally:
        stop_archivebox_process(process)
        kill_processes_for_data_dir(initialized_archive)


@pytest.mark.parametrize(
    "spec,expected",
    [
        ("[::]:5797", ("[::]", "5797")),
        ("::1", ("[::1]", "5797")),
        ("2001:db8::1", ("[2001:db8::1]", "5797")),
        ("[2001:db8::1]:8000", ("[2001:db8::1]", "8000")),
        ("[::ffff:127.0.0.1]:8000", ("127.0.0.1", "8000")),
        ("[::ffff:7f00:1]:8000", ("127.0.0.1", "8000")),
        ("::ffff:127.0.0.1", ("127.0.0.1", "5797")),
        ("localhost:8000", ("127.0.0.1", "8000")),
    ],
)
def test_server_parses_ipv6_bind_addresses(spec, expected):
    from archivebox.cli.archivebox_server import _parse_and_validate_bind_spec

    assert _parse_and_validate_bind_spec(spec) == expected


@pytest.mark.parametrize(
    "spec",
    ["[::1]garbage", "[::1", "[1:2:3]:5797", "999.1.1.1:5797", "[::1]:0", "[::1]:65536", "[::ffff:127.0.0.1%lo0]:5797"],
)
def test_server_rejects_invalid_bind_addresses(spec):
    from archivebox.cli.archivebox_server import _parse_and_validate_bind_spec

    with pytest.raises(SystemExit) as error:
        _parse_and_validate_bind_spec(spec)
    assert error.value.code == 1


@pytest.mark.timeout(120)
def test_server_starts_with_legacy_ipv6_listen_host(initialized_archive):
    """IPv6 brackets in a legacy LISTEN_HOST must not break the startup banner."""

    port = get_free_port()
    # An explicitly cleared BASE_URL selects setup. Legacy installs have
    # only LISTEN_HOST and should retain its bracketed IPv6 address.
    env = cli_env(live=True, LISTEN_HOST=f"[::]:{port}")
    server = None
    try:
        server = start_archivebox_server(
            initialized_archive,
            port=port,
            log_name="server-legacy-ipv6-listen-host.log",
            env=env,
        )
        log_text = server.log_path.read_text(encoding="utf-8", errors="replace")
        assert f"http://[::]:{port}/admin/" in log_text
        assert "MarkupError" not in log_text
    finally:
        if server is not None:
            stop_archivebox_process(server, signal.SIGTERM)
        kill_processes_for_data_dir(initialized_archive)


def test_runner_worker_uses_active_archivebox_module():
    from archivebox.workers.supervisord_util import RUNNER_WORKER, archivebox_cmd

    worker = RUNNER_WORKER()
    assert shlex.split(worker["command"]) == archivebox_cmd("run", "--daemon")
    assert worker["autorestart"] == "true"
    assert 'ARCHIVEBOX_RUNNER_DAEMON="1"' in worker["environment"]


def test_runner_worker_hook_uses_its_own_python_environment(tmp_path):
    """A supervisor started in another venv must launch hooks from the runner's venv."""
    import abx_plugins.plugins.base.utils as current_utils

    from archivebox.workers.supervisord_util import RUNNER_WORKER
    from django_supervisord_takeover.supervisord_util import worker_environment_value

    stale_venv = tmp_path / "stale-venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(stale_venv)], check=True, capture_output=True, text=True)

    worker = RUNNER_WORKER()
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join((str(stale_venv / "bin"), "/usr/bin", "/bin"))
    env["VIRTUAL_ENV"] = str(stale_venv)
    env.pop("PYTHONPATH", None)
    for key in ("PATH", "VIRTUAL_ENV"):
        value = worker_environment_value(worker, key)
        if value is not None:
            env[key] = value

    result = subprocess.run(
        [
            "/usr/bin/env",
            "python3",
            "-c",
            "import abx_plugins.plugins.base.utils as utils; print(utils.__file__)",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).resolve() == Path(current_utils.__file__).resolve()


def test_archivebox_worker_environment_clears_stale_venv_for_global_executable():
    from django_supervisord_takeover.supervisord_util import worker_environment, worker_environment_value

    executable = Path("/usr/bin/env")
    worker = {"environment": worker_environment([str(executable)])}
    assert worker_environment_value(worker, "VIRTUAL_ENV") == ""
    assert require(worker_environment_value(worker, "PATH")).split(os.pathsep)[0] == str(executable.parent)


def test_runtime_binary_wins_over_ambient_system_path(tmp_path):
    env = os.environ.copy()
    env["ABXPKG_LIB_DIR"] = str(tmp_path / "lib")
    env["PATH"] = "/usr/bin:/bin"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from archivebox.workers.supervisord_util import resolve_env_binary; print(resolve_env_binary('python3').resolve())",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )

    assert Path(result.stdout.strip().splitlines()[-1]) == Path(sys.executable).resolve()


@pytest.mark.parametrize("workers", [1, 2])
def test_real_uvicorn_http_and_graceful_shutdown(initialized_archive, free_tcp_port_factory, workers):
    import psutil
    import re
    import time

    # Empty collections render an empty state instead of the public results table.
    run_archivebox_cmd(
        ["snapshot", "create", "--status", "sealed", "https://www.djangoproject.com/"],
        cwd=initialized_archive,
        env=cli_env(PERMISSIONS="public"),
        check=True,
    )
    port = free_tcp_port_factory()
    env = cli_env(
        disable_extractors=True,
        DATA_DIR=str(initialized_archive),
        BASE_URL=f"http://archivebox.localhost:{port}",
        ALLOWED_HOSTS="*",
        PUBLIC_INDEX="True",
        SEARCH_BACKEND_ENGINE="sqlite",
        WEB_CONCURRENCY=str(workers),
    )
    log_path = initialized_archive / "uvicorn.log"
    with log_path.open("w") as log:
        worker = subprocess.Popen(
            [sys.executable, "-m", "archivebox.workers.http_server", "--host=127.0.0.1", f"--port={port}"],
            cwd=initialized_archive,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        process = psutil.Process(worker.pid)
        try:
            deadline = time.monotonic() + 20
            while log_path.read_text().count("Application startup complete") != workers:
                assert worker.poll() is None, log_path.read_text()
                assert time.monotonic() < deadline, log_path.read_text()
                time.sleep(0.05)
            server_pids = {int(pid) for pid in re.findall(r"Started server process \[(\d+)\]", log_path.read_text())}
            assert len(server_pids) == workers
            if workers > 1:
                assert worker.pid not in server_pids
                assert server_pids <= {child.pid for child in process.children()}
            with requests.Session() as client:
                client.trust_env = False
                headers = {"Host": f"web.archivebox.localhost:{port}"}
                health = client.get(f"http://127.0.0.1:{port}/health/", headers=headers, timeout=5)
                assert health.status_code == 200
                assert health.content == b"OK"
                public = client.get(f"http://127.0.0.1:{port}/public/", headers=headers, timeout=10)
                assert public.status_code == 200
                assert b"result_list" in public.content
            assert process.is_running()
            worker.send_signal(signal.SIGTERM)
            returncode = worker.wait(timeout=10)
            # Uvicorn re-raises the handled signal after orderly server shutdown.
            assert returncode in (0, -signal.SIGTERM)
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=10)
    logs = log_path.read_text()
    assert "Shutting down" in logs
    assert logs.count("Application shutdown complete") == workers
    assert {int(pid) for pid in re.findall(r"Finished server process \[(\d+)\]", logs)} == server_pids
    assert not psutil.pid_exists(worker.pid)
    assert all(not psutil.pid_exists(pid) for pid in server_pids)


def test_uvicorn_rejects_occupied_listener(initialized_archive):
    with socket.create_server(("127.0.0.1", 0)) as occupied:
        result = subprocess.run(
            [sys.executable, "-m", "archivebox.workers.http_server", "--host=127.0.0.1", f"--port={occupied.getsockname()[1]}"],
            cwd=initialized_archive,
            env=cli_env(disable_extractors=True, DATA_DIR=str(initialized_archive)),
            capture_output=True,
            text=True,
            timeout=20,
        )
    assert result.returncode != 0
    assert "Address already in use" in result.stderr


def test_uvicorn_worker_preserves_websocket_message_limit():
    from archivebox.workers.supervisord_util import SERVER_WORKER

    command = SERVER_WORKER("127.0.0.1", "5797")["command"]

    assert "archivebox.workers.http_server" in command
    assert "--ws-max-size=1048576" in command


@pytest.mark.parametrize("arena_limit", [None, "7"])
def test_uvicorn_worker_bounds_allocator_arenas_and_preserves_override(arena_limit):
    env = os.environ.copy()
    env.pop("MALLOC_ARENA_MAX", None)
    if arena_limit is not None:
        env["MALLOC_ARENA_MAX"] = arena_limit
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from archivebox.workers.supervisord_util import SERVER_WORKER; from django_supervisord_takeover.supervisord_util import worker_environment_value;"
            "print(worker_environment_value(SERVER_WORKER('127.0.0.1', '5797'), 'MALLOC_ARENA_MAX'))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == (arena_limit or "2")


@pytest.mark.parametrize("workers", [None, "1", "3"])
def test_uvicorn_worker_sizes_processes_and_preserves_override(workers):
    env = os.environ.copy()
    env.pop("WEB_CONCURRENCY", None)
    if workers is not None:
        env["WEB_CONCURRENCY"] = workers
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from archivebox.workers.supervisord_util import SERVER_WORKER; from django_supervisord_takeover.supervisord_util import worker_environment_value;"
            "workers = int(worker_environment_value(SERVER_WORKER('127.0.0.1', '5797'), 'WEB_CONCURRENCY'));"
            "assert workers >= 1; print(workers)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    if workers is not None:
        assert result.stdout.strip() == workers
    else:
        from archivebox.workers.resource_admission import ResourceAdmission
        import math

        assert int(result.stdout.strip()) <= max(1, math.ceil(ResourceAdmission().cpu_capacity()))


def test_python_workers_inherit_launcher_site_packages(tmp_path):
    import site

    from archivebox.workers.supervisord_util import SERVER_WORKER
    from django_supervisord_takeover.supervisord_util import SUPERVISORD_PARENT_WATCHDOG_WORKER, worker_environment_value

    # Packaged entry points can add dependencies after interpreter startup.
    # Exercise a fresh interpreter from a collection outside the project.
    packages = tmp_path / "lib" / "site-packages"
    packages.parent.mkdir()
    packages.symlink_to(Path(__file__).resolve().parents[2], target_is_directory=True)
    site.addsitedir(str(packages))
    try:
        workers = [
            SERVER_WORKER("127.0.0.1", "5797"),
            SUPERVISORD_PARENT_WATCHDOG_WORKER(owner_pid=1, owner_started_at=1, supervisord_pid=2, supervisord_started_at=2),
        ]
    finally:
        sys.path.remove(str(packages))

    for worker in workers:
        pythonpath = worker_environment_value(worker, "PYTHONPATH")
        assert pythonpath and str(packages) in pythonpath.split(os.pathsep)
        result = subprocess.run(
            [sys.executable, "-c", "import archivebox; print(archivebox.__file__)"],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": pythonpath},
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(result.stdout.strip()).samefile(packages / "archivebox" / "__init__.py")


def test_uvicorn_worker_uses_callers_python_runtime(tmp_path):
    from archivebox.workers.supervisord_util import SERVER_WORKER
    from django_supervisord_takeover.supervisord_util import worker_environment_value

    worker = SERVER_WORKER("127.0.0.1", "5797")
    command = shlex.split(worker["command"])
    assert command[:3] == [sys.executable, "-m", "archivebox.workers.http_server"]

    stale_venv = tmp_path / "stale-venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(stale_venv)], check=True, capture_output=True, text=True)
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join((str(stale_venv / "bin"), "/usr/bin", "/bin"))
    env["VIRTUAL_ENV"] = str(stale_venv)
    for key in ("PATH", "VIRTUAL_ENV"):
        value = worker_environment_value(worker, key)
        if value is not None:
            env[key] = value

    result = subprocess.run([*command, "--help"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "Run Uvicorn with explicit listeners" in result.stdout


@pytest.mark.parametrize("in_docker,port", [(False, "5797"), (False, "8000"), (True, "5797"), (True, "9579")])
@pytest.mark.parametrize("debug", [False, True])
def test_port_compatibility_does_not_add_listeners_outside_docker_defaults(tmp_path, in_docker, port, debug):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from archivebox.config.common import get_config;"
            "from archivebox.workers.supervisord_util import build_server_worker_plan;"
            "import json,sys;"
            "config=get_config();"
            "workers,_,_=build_server_worker_plan(config=config,host='127.0.0.1',"
            "port=sys.argv[1],debug=sys.argv[2]=='True',reload=False,nothreading=False);"
            "print(json.dumps([worker for worker,lazy in workers]))",
            port,
            str(debug),
        ],
        cwd=tmp_path,
        env=cli_env(
            IN_DOCKER=str(in_docker),
            SEARCH_BACKEND_SONIC_ENABLED="False",
            PEERS_ENABLED="False",
            DISPLAY="",
            ARCHIVEBOX_VNC_PERSONA="",
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    workers = json.loads(result.stdout)
    assert [worker["name"] for worker in workers] == [
        "worker_runserver" if debug else "worker_uvicorn",
        "worker_runner",
        "worker_maintenance",
    ]
    assert "--maintenance-only" not in shlex.split(workers[1]["command"])
    assert shlex.split(workers[2]["command"])[-2:] == ["--daemon", "--maintenance-only"]
    command = shlex.split(workers[0]["command"])
    assert "--endpoint" not in command
    assert (f"127.0.0.1:{port}" if debug else f"--port={port}") in command


def test_supervisord_parent_watchdog_does_not_start_another_archivebox_runtime():
    from django_supervisord_takeover import supervisord_util

    worker = supervisord_util.SUPERVISORD_PARENT_WATCHDOG_WORKER(
        owner_pid=101,
        owner_started_at=1001.5,
        supervisord_pid=202,
        supervisord_started_at=2002.5,
    )
    command = shlex.split(worker["command"])
    watchdog_script = Path(supervisord_util.__file__).with_name("supervisord_parent_watchdog.py")

    assert command == [
        sys.executable,
        str(watchdog_script),
        "--owner-pid=101",
        "--owner-started-at=1001.5",
        "--supervisord-pid=202",
        "--supervisord-started-at=2002.5",
    ]
    assert Path(command[1]).name == "supervisord_parent_watchdog.py"
    assert "archivebox" not in Path(command[0]).name
    assert "manage" not in command


def test_server_worker_memory_preflight_fails_before_starting_supervisord(caplog):
    from archivebox.workers.supervisord_util import MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES, require_server_worker_memory

    require_server_worker_memory(MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES)
    with pytest.raises(SystemExit) as err:
        require_server_worker_memory(MIN_SERVER_WORKER_AVAILABLE_MEMORY_BYTES - 1)

    assert err.value.code == 1
    output = caplog.text
    assert "Not enough available memory" in output
    assert "No server, runner, or plugin workers were started" in output


def test_reload_workers_use_active_archivebox_module():
    from archivebox.workers.supervisord_util import RUNNER_WATCH_WORKER, RUNSERVER_WORKER, archivebox_cmd

    runserver = RUNSERVER_WORKER("127.0.0.1", "5797", reload=True)
    watcher = RUNNER_WATCH_WORKER()

    assert runserver["name"] == "worker_runserver"
    assert shlex.split(runserver["command"]) == archivebox_cmd("manage", "runserver", "127.0.0.1:5797")
    assert 'ARCHIVEBOX_RUNSERVER="1"' in runserver["environment"]
    assert 'ARCHIVEBOX_AUTORELOAD="1"' in runserver["environment"]

    assert watcher["name"] == "worker_runner_watch"
    assert shlex.split(watcher["command"]) == archivebox_cmd("manage", "runner_watch")


def test_server_daemon_starts_real_plugin_owned_sonic_worker(initialized_archive, archivebox_daemon_server):
    sonic_env = _resolve_sonic_env(initialized_archive)
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sonic",
        **sonic_env,
    )
    state = server.wait_for_workers(("worker_uvicorn", "worker_sonic", "worker_runner", "worker_maintenance"))

    assert state["worker_uvicorn"]["statename"] == "RUNNING", state
    assert state["worker_runner"]["statename"] == "RUNNING", state
    assert state["worker_maintenance"]["statename"] == "RUNNING", state
    assert state["worker_maintenance"]["pid"] != state["worker_runner"]["pid"]
    assert state["worker_sonic"]["statename"] == "RUNNING", state
    assert "sonic" in state["worker_sonic"]["name"]


@pytest.mark.timeout(300)
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("queued", [False, True])
def test_foreground_runner_starts_enabled_plugin_daemon_before_snapshot_hooks(initialized_archive, recursive_test_site, queued):
    from archivebox.core.models import ArchiveResult
    from archivebox.crawls.models import Crawl
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    env = cli_env(
        PLUGINS="wget",
        SEARCH_BACKEND_SONIC_HOST_NAME="127.0.0.1",
        SEARCH_BACKEND_SONIC_PORT=str(get_free_port()),
        ABXPKG_LIB_DIR=str(initialized_archive / "lib"),
    )
    result = run_archivebox_cmd(
        ["add", *(["--bg"] if queued else []), "--depth=0", "--plugins=wget,search_backend_sonic", recursive_test_site["root_url"]],
        cwd=initialized_archive,
        env=env,
        timeout=300,
    )

    assert result.returncode == 0, result.stderr or result.stdout
    if queued:
        # A standalone runner has no parent server to start the crawl's services.
        with use_archivebox_db(initialized_archive):
            crawl_id = Crawl.objects.get().pk
        env.pop("PLUGINS")
        result = run_archivebox_cmd(["run", f"--crawl-id={crawl_id}"], cwd=initialized_archive, env=env, timeout=300)
        assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(initialized_archive):
        sonic_result = ArchiveResult.objects.get(plugin="search_backend_sonic")
    assert sonic_result.status == ArchiveResult.StatusChoices.SUCCEEDED
    assert sonic_result.output_str.endswith("kb text indexed")
    supervisord_log = (initialized_archive / "logs" / "supervisord.log").read_text(encoding="utf-8", errors="replace")
    assert "spawned: 'worker_sonic' with pid" in supervisord_log


@pytest.mark.django_db(transaction=True)
def test_foreground_add_uses_callers_environment_with_existing_supervisor(archivebox_daemon_server, recursive_test_site):
    from archivebox.core.models import ArchiveResult
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    server = archivebox_daemon_server(PLUGINS="htmltotext", WGET_ENABLED="False")
    state = server.wait_for_workers(("worker_uvicorn", "worker_runner"))
    # The server's canonical switch and selector must not shadow the foreground
    # command's alias or its explicit selection when they share Supervisor.
    env = {**server.env, "SAVE_WGET": "True", "WGET_TIMEOUT": "37"}
    env.pop("WGET_ENABLED")
    result = run_archivebox_cmd(["add", "--plugins=wget", recursive_test_site["root_url"]], cwd=server.data_dir, env=env)
    assert result.returncode == 0, result.stderr or result.stdout
    with use_archivebox_db(server.data_dir):
        capture = ArchiveResult.objects.get(plugin="wget")
        assert capture.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert capture.process.exit_code == 0
        assert str(capture.process.env["WGET_TIMEOUT"]) == "37"
        assert (capture.snapshot.output_dir / capture.output_str).is_file()
        assert not ArchiveResult.objects.filter(plugin="htmltotext").exists()
    assert server.worker_state()["worker_uvicorn"]["pid"] == state["worker_uvicorn"]["pid"]


@pytest.mark.parametrize("worker", ["worker_runner", "worker_maintenance"])
def test_server_daemon_restarts_runner_killed_by_signal(archivebox_daemon_server, worker):
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sqlite",
    )
    state = server.wait_for_workers(("worker_uvicorn", "worker_runner", "worker_maintenance"))
    other = "worker_runner" if worker == "worker_maintenance" else "worker_maintenance"
    other_pid = state[other]["pid"]
    old_runner_pid = state[worker]["pid"]
    supervisord_log = server.data_dir / "logs" / "supervisord.log"
    spawn_text = f"spawned: '{worker}' with pid"
    spawn_count = supervisord_log.read_text(encoding="utf-8", errors="replace").count(spawn_text)

    os.kill(old_runner_pid, signal.SIGTERM)

    wait_for_log_count(supervisord_log, spawn_text, spawn_count + 1, timeout=30)
    state = server.worker_state()
    runner = state[worker]
    assert runner["statename"] == "RUNNING", state
    assert runner["pid"] != old_runner_pid, state

    assert state[other]["pid"] == other_pid, state
    assert state["worker_uvicorn"]["statename"] == "RUNNING", state


@pytest.mark.django_db(transaction=True)
def test_server_automatically_finishes_interrupted_capture_and_next_url(archivebox_daemon_server, blocking_http_server):
    """A restarted worker must finish queued work without an extract/resume command."""
    import time

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", PLUGINS="wget", SAVE_WGET="True", CRAWL_MAX_CONCURRENT_SNAPSHOTS="1")
    state = server.wait_for_workers(("worker_uvicorn", "worker_runner"))
    old_runner_pid = state["worker_runner"]["pid"]
    urls = [blocking_http_server.url + "first", blocking_http_server.url + "second"]
    added = run_archivebox_cmd(["add", "--bg", "--plugins=wget", *urls], cwd=server.data_dir, env=server.env)
    assert added.returncode == 0, added.stderr or added.stdout
    try:
        deadline = time.monotonic() + 30
        assert blocking_http_server.request_started.wait(30), "The real wget hook did not begin its request"
        with use_archivebox_db(server.data_dir):
            # wget can reach the server before the ProcessStartedEvent handler
            # commits the row. Both must be ready before we kill the runner.
            original_results = ArchiveResult.objects.filter(snapshot__url=urls[0], plugin="wget")
            while not original_results.exists():
                assert time.monotonic() < deadline, "The running wget hook was not recorded"
                time.sleep(0.05)
            original = original_results.select_related("process__parent").get()
            assert original.status == ArchiveResult.StatusChoices.STARTED
            assert original.process.parent is not None
            assert original.process.parent.pid == old_runner_pid
            original_id, original_process_id = original.pk, original.process_id
            interrupted_process = original.process.proc
            assert interrupted_process is not None
            interrupted_children = interrupted_process.children(recursive=True)
            assert interrupted_children, "The real wget download must be running before its owner is killed"

        supervisord_log = server.data_dir / "logs" / "supervisord.log"
        spawn_text = "spawned: 'worker_runner' with pid"
        spawn_count = supervisord_log.read_text().count(spawn_text)
        blocking_http_server.request_started.clear()
        os.kill(old_runner_pid, signal.SIGKILL)
        wait_for_log_count(supervisord_log, spawn_text, spawn_count + 1, timeout=30)
        replacement = server.wait_for_workers(("worker_uvicorn", "worker_runner"))
        assert replacement["worker_runner"]["pid"] != old_runner_pid
        assert blocking_http_server.request_started.wait(30), "The replacement worker did not resume the interrupted request"
        for old_process in [interrupted_process, *interrupted_children]:
            assert not (old_process.is_running() and pid_is_alive(old_process.pid)), (
                "Replacement runner left the interrupted wget hook or its child process alive"
            )
        blocking_http_server.release_response.set()

        deadline = time.monotonic() + 60
        while True:
            with use_archivebox_db(server.data_dir):
                states = list(Snapshot.objects.filter(url__in=urls).values_list("url", "status"))
            if len(states) == 2 and all(status == Snapshot.StatusChoices.SEALED for _, status in states):
                break
            assert time.monotonic() < deadline, states
            time.sleep(0.25)

        with use_archivebox_db(server.data_dir):
            results = list(
                ArchiveResult.objects.filter(snapshot__url__in=urls, plugin="wget").select_related(
                    "snapshot__crawl__created_by",
                    "process",
                ),
            )
        assert len(results) == 2
        for result in results:
            assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
            assert result.process.exit_code == 0
            assert (result.snapshot.output_dir / result.output_str).read_bytes() == (
                b"<html><head><title>Barrier</title></head><body>released</body></html>"
            )
        resumed = next(result for result in results if result.snapshot.url == urls[0])
        assert resumed.pk == original_id
        assert resumed.process_id != original_process_id
    finally:
        blocking_http_server.release_response.set()


def test_live_server_machine_search_engine_update_reaches_subsequent_snapshot_runtime(archivebox_daemon_server):
    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite")
    server.wait_for_workers(("worker_uvicorn", "worker_runner"))

    setup_result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import django;"
                "django.setup();"
                "from archivebox.base_models.models import get_or_create_system_user_pk;"
                "from archivebox.crawls.models import Crawl;"
                "from archivebox.core.models import Snapshot;"
                "from archivebox.machine.models import Machine;"
                "machine = Machine.current();"
                "machine.config = {**dict(machine.config or {}), 'SEARCH_BACKEND_ENGINE': 'sqlite'};"
                "machine.save(update_fields=['config', 'modified_at']);"
                "crawl = Crawl.objects.create("
                "urls='https://example.com/live-machine-search-config',"
                "created_by_id=get_or_create_system_user_pk(),"
                "config={},"
                ");"
                "snapshot = Snapshot.objects.create("
                "url='https://example.com/live-machine-search-config',"
                "crawl=crawl,"
                ");"
                "print(snapshot.id)"
            ),
        ],
        cwd=server.data_dir,
        env=server.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert setup_result.returncode == 0, setup_result.stderr or setup_result.stdout
    snapshot_id = setup_result.stdout.strip().splitlines()[-1]

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import django,json;"
                "django.setup();"
                "from archivebox.core.models import Snapshot;"
                "from archivebox.config.common import get_config;"
                f"snapshot = Snapshot.objects.select_related('crawl').get(id='{snapshot_id}');"
                "runtime = get_config(snapshot=snapshot).for_crawl_runtime("
                "crawl=snapshot.crawl,"
                "snapshot=snapshot,"
                "extra_context={'snapshot_id': str(snapshot.id)},"
                ");"
                "print(json.dumps({"
                "'sqlite_enabled': runtime.get('SEARCH_BACKEND_SQLITE_ENABLED'),"
                "'engine_in_runtime': 'SEARCH_BACKEND_ENGINE' in runtime,"
                "}))"
            ),
        ],
        cwd=server.data_dir,
        env=server.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    resolved = json.loads(result.stdout.strip().splitlines()[-1])
    assert resolved == {"sqlite_enabled": True, "engine_in_runtime": False}


def test_unavailable_external_sonic_does_not_start_a_local_index(archivebox_daemon_server):
    # A cluster may start before its shared service or internal DNS. Never
    # attempt to bind the remote address or take ownership of that service.
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sonic",
        SEARCH_BACKEND_SONIC_HOST_NAME="sonic.invalid",
        PLUGINS="wget,search_backend_sonic",
        ARCHIVEBOX_MACHINE_ID="lemon",
    )
    state = server.wait_for_workers(("worker_runner", "worker_uvicorn"))
    assert state["worker_sonic"] is None
    assert not (server.data_dir / "sonic" / "config.cfg").exists()


def test_sonic_and_runner_restart_independently(initialized_archive, archivebox_daemon_server):
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sonic",
        ARCHIVEBOX_MACHINE_ID="lime",
        **_resolve_sonic_env(initialized_archive),
    )
    names = ("worker_uvicorn", "worker_runner", "worker_sonic")
    state = server.wait_for_workers(names)
    log = server.data_dir / "logs" / "supervisord.log"
    for victim in ("worker_sonic", "worker_runner"):
        success = f"success: {victim} entered RUNNING state,"
        count = log.read_text().count(success)
        os.kill(state[victim]["pid"], signal.SIGKILL)
        wait_for_log_count(log, success, count + 1, timeout=30)
        replacement = server.wait_for_workers(names)
        for name in names:
            assert (replacement[name]["pid"] != state[name]["pid"]) == (name == victim)
        result = run_archivebox_cmd(["list", "--search=contents", "--csv=url", "not-indexed"], cwd=server.data_dir, env=server.env)
        assert result.returncode == 0 and result.stdout == "", result.stderr
        state = replacement


def test_sonic_worker_is_disabled_when_sonic_disabled(archivebox_daemon_server):
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sonic",
        SEARCH_BACKEND_SONIC_ENABLED="False",
    )
    state = server.worker_state()

    assert state["worker_sonic"] is None, state


def test_plugin_service_reuses_real_running_worker_without_preparing(initialized_archive, archivebox_daemon_server):
    from archivebox.plugins.services import ensure_plugin_services

    sonic_port = get_free_port()
    sonic_env = _resolve_sonic_env(initialized_archive)
    server = archivebox_daemon_server(
        SEARCH_BACKEND_ENGINE="sonic",
        SEARCH_BACKEND_SONIC_PORT=str(sonic_port),
        **sonic_env,
    )
    state = server.wait_for_workers(("worker_sonic",))
    assert state["worker_sonic"]["statename"] == "RUNNING", state
    config_path = server.data_dir / "sonic" / "config.cfg"
    before = config_path.stat().st_mtime_ns
    result = ensure_plugin_services(
        SimpleNamespace(
            DATA_DIR=str(server.data_dir),
            SEARCH_BACKEND_SONIC_ENABLED=True,
            SEARCH_BACKEND_SONIC_HOST_NAME="127.0.0.1",
            SEARCH_BACKEND_SONIC_PORT=sonic_port,
            SEARCH_BACKEND_SONIC_PASSWORD="SecretPassword",
            SONIC_BINARY=sonic_env["SONIC_BINARY"],
        ),
        plugin_names={"search_backend_sonic"},
    )
    assert result == [{"name": "worker_sonic", "statename": "RUNNING"}]
    assert config_path.stat().st_mtime_ns == before


def test_supervisord_sync_does_not_start_duplicate_sonic_listener(initialized_archive, db):
    from archivebox.plugins.services import get_plugin_services, prepare_service_worker

    from archivebox.tests.test_orm_helpers import use_archivebox_db
    from archivebox.workers.supervisord_util import supervisord
    from django_supervisord_takeover.supervisord_util import get_worker

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    sonic_port = listener.getsockname()[1]
    services = get_plugin_services(
        SimpleNamespace(
            DATA_DIR=str(initialized_archive),
            SEARCH_BACKEND_ENGINE="sonic",
            SEARCH_BACKEND_SONIC_HOST_NAME="127.0.0.1",
            SEARCH_BACKEND_SONIC_PORT=sonic_port,
            SEARCH_BACKEND_SONIC_PASSWORD="SecretPassword",
            SONIC_BINARY="sonic",
        ),
        plugin_names={"search_backend_sonic"},
    )
    worker = prepare_service_worker(services["worker_sonic"])
    assert worker is not None

    try:
        with use_archivebox_db(initialized_archive):
            supervisor = supervisord().get_or_create_supervisord_process(daemonize=False)
            state = supervisord().sync_supervisord_workers(supervisor, [(worker, False)], prune=True)
            sonic_state = state["worker_sonic"]
            assert sonic_state["statename"] != "RUNNING", sonic_state
            assert require(get_worker(supervisor, "worker_sonic"))["statename"] != "RUNNING"
    finally:
        listener.close()
        with use_archivebox_db(initialized_archive):
            supervisord().stop_existing_supervisord_process()


def test_supervisord_takeover_stops_all_live_process_rows(initialized_archive, db):
    import psutil
    from django.utils import timezone

    from archivebox.config import CONSTANTS
    from archivebox.machine.models import Machine, Process
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    env = cli_env()
    procs = []
    try:
        for _index in range(2):
            proc = run_archivebox_cmd(
                ["run", "--daemon"],
                cwd=initialized_archive,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                wait=False,
            )
            procs.append(proc)
            started_at = datetime.fromtimestamp(psutil.Process(proc.pid).create_time(), tz=timezone.get_current_timezone())
            with use_archivebox_db(initialized_archive):
                Process.objects.create(
                    machine=Machine.current(),
                    process_type=Process.TypeChoices.SUPERVISORD,
                    worker_type="supervisord",
                    pwd=str(CONSTANTS.DATA_DIR),
                    cmd=[],
                    pid=proc.pid,
                    started_at=started_at,
                    status=Process.StatusChoices.RUNNING,
                )

        with use_archivebox_db(initialized_archive):
            from archivebox.workers.supervisord_util import supervisord

            supervisord().stop_existing_supervisord_process()

        for proc in procs:
            proc.wait(timeout=10)
        with use_archivebox_db(initialized_archive):
            assert not Process.objects.filter(
                process_type=Process.TypeChoices.SUPERVISORD,
                status=Process.StatusChoices.RUNNING,
                pwd=str(CONSTANTS.DATA_DIR),
            ).exists()
    finally:
        for proc in procs:
            stop_archivebox_process(proc, signal.SIGTERM)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("stop_signal", "expected_notice"),
    [
        (signal.SIGHUP, "Got SIGHUP"),
        (signal.SIGINT, "Got SIGINT"),
        (signal.SIGTERM, "Got SIGTERM"),
        (signal.SIGKILL, None),
    ],
)
def test_live_server_signal_exit_and_resume_uses_existing_supervisor_state(initialized_archive, stop_signal, expected_notice):

    env = cli_env(live=True, WEB_CONCURRENCY="2")
    port = get_free_port()
    server = None
    resumed = None
    try:
        server = start_archivebox_server(initialized_archive, port=port, log_name=f"server-{stop_signal.name}.log", env=env)
        server_log = server.log_path
        # HTTP readiness can precede the foreground tail scope. Exercise its
        # actual signal policy, where interrupting Popen.poll stranded reaping.
        wait_for_log(server_log, "Tailing worker logs (Ctrl+C to stop)...")

        os.kill(server.pid, stop_signal)
        server.wait(timeout=20)

        if expected_notice:
            log_text = server_log.read_text(encoding="utf-8", errors="replace")
            assert server.returncode == 0, log_text
            markers = [
                expected_notice,
                "[shutdown] owned supervisor cleanup begin",
                "[shutdown] owned supervisor cleanup complete",
                "[shutdown] record server exit begin",
                "[shutdown] record server exit complete",
                "[shutdown] close DB connections begin",
                "[shutdown] close DB connections complete",
                "ArchiveBox server shut down gracefully",
            ]
            offsets = [log_text.index(marker) for marker in markers]
            assert offsets == sorted(offsets), log_text
            worker_log = (initialized_archive / "logs" / "worker_uvicorn.log").read_text()
            assert worker_log.count("Application shutdown complete") == 2, worker_log
            supervisor_log = (initialized_archive / "logs" / "supervisord.log").read_text()
            assert "killing 'worker_uvicorn' with SIGKILL" not in supervisor_log, supervisor_log
            from archivebox.machine.models import PROCESS_PID_NAMESPACE_KEY
            from django_machine_process.models import get_current_pid_namespace

            # Read the completed command before another CLI can reap local
            # stale rows; a new Compose container cannot validate this PID.
            connection = sqlite3.connect(f"file:{initialized_archive / 'index.sqlite3'}?mode=ro", uri=True)
            try:
                command = connection.execute(
                    "SELECT status, exit_code, ended_at, retry_at FROM machine_process WHERE pid = ? AND process_type = 'server'",
                    (server.pid,),
                ).fetchone()
                supervisor = connection.execute(
                    "SELECT env FROM machine_process WHERE process_type = 'supervisord' ORDER BY started_at DESC LIMIT 1",
                ).fetchone()
                assert supervisor is not None
                assert json.loads(supervisor[0])[PROCESS_PID_NAMESPACE_KEY] == get_current_pid_namespace()
            finally:
                connection.close()
            assert command is not None
            assert command[0] == "exited"
            assert command[1] == 0
            assert command[2] is not None
            assert command[3] is None
            assert_no_processes_for_data_dir(initialized_archive, timeout=12)

        resumed = start_archivebox_server(initialized_archive, port=port, log_name=f"server-{stop_signal.name}-resumed.log", env=env)
        resumed_log = resumed.log_path
        wait_for_log(resumed_log, "Tailing worker logs (Ctrl+C to stop)...")
        result = run_archivebox_cmd(["status"], cwd=initialized_archive, env=env, timeout=60)
        assert result.returncode == 0, result.stderr or result.stdout

        os.kill(resumed.pid, signal.SIGTERM)
        resumed.wait(timeout=20)
        resumed_text = resumed_log.read_text(encoding="utf-8", errors="replace")
        assert resumed.returncode == 0, resumed_text
        assert "Got SIGTERM" in resumed_text, resumed_text
        assert "ArchiveBox server shut down gracefully" in resumed_text, resumed_text
        assert_no_processes_for_data_dir(initialized_archive, timeout=12)
    finally:
        for proc in (server, resumed):
            if proc is not None:
                stop_archivebox_process(proc, signal.SIGTERM)
        kill_processes_for_data_dir(initialized_archive)


@pytest.mark.timeout(180)
def test_live_daemonized_server_keeps_supervisord_owned_by_archivebox_parent(initialized_archive):

    env = cli_env(live=True)
    port = get_free_port()
    bind_url = f"http://127.0.0.1:{port}"
    try:
        result = run_archivebox_cmd(
            ["server", "--daemonize", f"127.0.0.1:{port}"],
            cwd=initialized_archive,
            env=env,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        _wait_for_archivebox_workers(initialized_archive, env, ("worker_uvicorn", "worker_runner"), timeout=30)
        assert_port_open("127.0.0.1", port, timeout=30)

        server_process = find_process(
            lambda _proc, command: "archivebox" in command and " server " in f" {command} " and bind_url.replace("http://", "") in command,
        )
        supervisord = find_process(
            lambda proc, command: proc.ppid() == server_process.pid and "supervisord" in command,
        )
        find_process(
            lambda proc, command: proc.ppid() == supervisord.pid and "supervisord_parent_watchdog.py" in command,
        )

        os.kill(server_process.pid, signal.SIGTERM)
        wait_for_pid_to_disappear(server_process.pid, timeout=10)
        wait_for_pid_to_disappear(supervisord.pid, timeout=20)
        assert_no_processes_for_data_dir(initialized_archive, timeout=12)
    finally:
        kill_processes_for_data_dir(initialized_archive)
        assert_no_processes_for_data_dir(initialized_archive, timeout=12)


@pytest.mark.timeout(240)
def test_live_servers_in_different_data_dirs_do_not_interfere(initialized_archive):

    first_data_dir = initialized_archive
    second_data_dir = initialized_archive.parent / f"{initialized_archive.name}-second"
    second_data_dir.mkdir()
    second_env = cli_env(live=True)
    _cmd_result = run_archivebox_cmd(["init"], cwd=second_data_dir, env=second_env, timeout=90)
    stdout, stderr, returncode = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
    assert returncode == 0, stderr or stdout

    first_port = get_free_port()
    second_port = get_free_port()
    first = None
    second = None
    first_resumed = None
    try:
        first = start_archivebox_server(
            first_data_dir,
            port=first_port,
            log_name="server-first-data-dir.log",
            env=cli_env(live=True),
        )
        second = start_archivebox_server(second_data_dir, port=second_port, log_name="server-second-data-dir.log", env=second_env)

        _cmd_result = run_archivebox_cmd(
            ["status"],
            cwd=first_data_dir,
            env=cli_env(live=True),
            timeout=60,
        )
        first_stdout, first_stderr, first_returncode = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        _cmd_result = run_archivebox_cmd(
            ["status"],
            cwd=second_data_dir,
            env=second_env,
            timeout=60,
        )
        second_stdout, second_stderr, second_returncode = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        assert first_returncode == 0, first_stderr or first_stdout
        assert second_returncode == 0, second_stderr or second_stdout

        stop_archivebox_process(first, signal.SIGTERM)
        first = None
        assert pid_is_alive(second.pid), "stopping one DATA_DIR server must not stop another DATA_DIR server"

        first_resumed = start_archivebox_server(
            first_data_dir,
            port=first_port,
            log_name="server-first-data-dir-resumed.log",
            env=cli_env(live=True),
        )
        assert pid_is_alive(second.pid), "restarting one DATA_DIR server must not take over another DATA_DIR supervisor"
    finally:
        for proc in (first, first_resumed, second):
            if proc is not None:
                stop_archivebox_process(proc, signal.SIGTERM)
        kill_processes_for_data_dir(first_data_dir)
        kill_processes_for_data_dir(second_data_dir)
        assert_no_processes_for_data_dir(first_data_dir, timeout=12)
        assert_no_processes_for_data_dir(second_data_dir, timeout=12)


def test_server_worker_count_update_restores_http_readiness(archivebox_daemon_server):
    server = archivebox_daemon_server(SEARCH_BACKEND_ENGINE="sqlite", WEB_CONCURRENCY="1")
    worker_log = server.data_dir / "logs" / "worker_uvicorn.log"
    wait_for_log_count(worker_log, "Application startup complete.", 1)
    before = server.wait_for_workers(("worker_uvicorn",))["worker_uvicorn"]["pid"]

    socket_path = (
        _run_archivebox_manage_shell(
            server.data_dir,
            server.env,
            "from archivebox.workers.supervisord_util import supervisord; print(supervisord().get_sock_file())",
        )
        .strip()
        .splitlines()[-1]
    )
    config_dir = Path(socket_path).parent
    worker_config = config_dir / "workers" / "worker_uvicorn.conf"
    config = worker_config.read_text()
    assert 'WEB_CONCURRENCY="1"' in config
    worker_config.write_text(config.replace('WEB_CONCURRENCY="1"', 'WEB_CONCURRENCY="2"'))

    subprocess.run(
        [str(Path(sys.executable).with_name("supervisorctl")), "-c", str(config_dir / "supervisord.conf"), "update", "worker_uvicorn"],
        cwd=server.data_dir,
        capture_output=True,
        text=True,
        timeout=45,
        check=True,
    )
    wait_for_log_count(worker_log, "Application startup complete.", 3, timeout=20)
    after = server.worker_state()["worker_uvicorn"]
    assert after["statename"] == "RUNNING" and after["pid"] != before, after
    response = get_http_response(server.port, host=f"127.0.0.1:{server.port}", path="/health/", timeout=5)
    assert response.status_code == 200 and response.headers.get("X-ArchiveBox-Health") == "OK"
