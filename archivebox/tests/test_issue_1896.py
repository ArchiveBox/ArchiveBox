# ci-runner: hosted
# ci-workers: 2
# Each CLI starts its own supervisor and browser. Four concurrent starts
# on a hosted runner can exhaust the Chrome debug port startup budget.
# The CLI must finish the capture in both Chrome isolation modes. The shared
# host can hit its memory reserve and kill snapshot Chrome during startup.
"""Regression coverage for collection cookie paths and config edits on upgrade."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from archivebox.config.configset import read_ini_config
from archivebox.machine.models import Process
from archivebox.tests.conftest import run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db


# Resolve shared Chrome through abxpkg before the bounded Persona crawl.
@pytest.mark.usefixtures("browser_runtime")
@pytest.mark.parametrize("persona_name", ["Default", "default"])
@pytest.mark.django_db(transaction=True)
def test_add_reuses_persona_ignoring_case(initialized_archive, httpserver, persona_name):
    """Either spelling reuses the same authenticated persona without moving files."""
    run_archivebox_cmd(["persona", "create", "Default", "default"], cwd=initialized_archive, check=True)
    persona_dir = initialized_archive / "personas" / "Default"
    (persona_dir / "auth.json").touch()
    (persona_dir / "cookies.txt").write_text(
        "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t2147483647\tissue1896\timported\n",
    )
    original_inode = (persona_dir / "cookies.txt").stat().st_ino
    httpserver.expect_request("/").respond_with_data(
        "<html><head><title>Existing persona capture</title></head><body>"
        '<output id="cookies"></output><script>document.getElementById("cookies").textContent = document.cookie;</script>'
        "</body></html>",
        content_type="text/html",
    )
    result = run_archivebox_cmd(
        ["add", "--persona", persona_name, "--plugins=dom", httpserver.url_for("/").replace("localhost", "127.0.0.1")],
        cwd=initialized_archive,
        timeout=180,
        env={"CHROME_SANDBOX": "false"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = list((initialized_archive / "archive" / "users").glob("*/snapshots/**/dom/output.html"))
    assert len(outputs) == 1, result.stdout + result.stderr
    assert "issue1896=imported" in outputs[0].read_text()
    assert (persona_dir / "cookies.txt").stat().st_ino == original_inode
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        assert db.execute("SELECT name FROM personas_persona ORDER BY name").fetchall() == [("Default",)]
        assert db.execute("SELECT status FROM core_archiveresult WHERE plugin='dom'").fetchall() == [("succeeded",)]
    with use_archivebox_db(initialized_archive):
        hooks = Process.objects.filter(process_type=Process.TypeChoices.HOOK)
        assert hooks
        assert all(hook.env["ACTIVE_PERSONA"] == "Default" for hook in hooks)
        # The persona name is shared across the crawl, even with isolated profiles.
        assert all("ACTIVE_PERSONA" not in env for env in hooks.values_list("env", flat=True))


@pytest.mark.usefixtures("browser_runtime")
@pytest.mark.parametrize("contents,explicit", [("", True), ("not JSON", True), ("not JSON", False)])
def test_add_rejects_invalid_persona_auth_with_safe_diagnostic(initialized_archive, httpserver, contents, explicit):
    persona_dir = initialized_archive / "personas" / "Default"
    persona_dir.mkdir(parents=True, exist_ok=True)
    auth_file = persona_dir / "auth.json"
    auth_file.write_text(contents)
    if explicit:
        run_archivebox_cmd(
            ["config", "--set", "AUTH_STORAGE_FILE=personas/Default/auth.json"],
            cwd=initialized_archive,
            check=True,
        )
    result = run_archivebox_cmd(
        ["add", "--plugins=dom", httpserver.url_for("/")],
        cwd=initialized_archive,
        timeout=180,
        env={"CHROME_SANDBOX": "false"},
    )
    assert result.returncode == 1, result.stdout + result.stderr
    logs = list((initialized_archive / "archive" / "users").glob("*/crawls/**/chrome/*.stderr.log"))
    assert logs
    stderr = "\n".join(log.read_text() for log in logs)
    prefix = "ERROR: chrome startup "
    diagnostics = [json.loads(line.removeprefix(prefix)) for line in stderr.splitlines() if line.startswith(prefix)]
    expected_reason = "invalid_auth_json" if contents else "empty_auth_json"
    expected_message = (
        "Invalid JSON cookie export: expected a JSON object containing a cookies array"
        if contents
        else "Invalid JSON cookie export: file is empty"
    )
    assert len(diagnostics) == 1
    assert diagnostics[0]["reason"] == expected_reason
    assert diagnostics[0]["message"] == expected_message
    assert str(auth_file) not in stderr
    if contents:
        assert contents not in stderr
    assert not list((initialized_archive / "archive" / "users").glob("*/snapshots/**/dom/output.html"))
    assert auth_file.read_text() == contents


@pytest.mark.usefixtures("browser_runtime")
@pytest.mark.parametrize("cookie_file_exists", [True, False])
@pytest.mark.parametrize("isolation", ["crawl", "snapshot"])
@pytest.mark.django_db(transaction=True)
def test_add_with_empty_autodiscovered_persona_auth(initialized_archive, httpserver, cookie_file_exists, isolation):
    """An empty auth placeholder must not block a crawl or hide Netscape cookies."""
    persona_dir = initialized_archive / "personas" / "Default"
    persona_dir.mkdir(parents=True, exist_ok=True)
    auth_file = persona_dir / "auth.json"
    auth_file.touch()
    cookies_file = persona_dir / "cookies.txt"
    cookies_file.write_text(
        "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t2147483647\tissue1896\timported\n" if cookie_file_exists else "",
    )
    httpserver.expect_request("/").respond_with_data(
        '<html><title>Empty persona auth</title><body><output id="cookies"></output>'
        '<script>document.getElementById("cookies").textContent = document.cookie;</script></body></html>',
        content_type="text/html",
    )
    result = run_archivebox_cmd(
        ["add", "--plugins=dom", httpserver.url_for("/").replace("localhost", "127.0.0.1")],
        cwd=initialized_archive,
        timeout=180,
        env={"CHROME_SANDBOX": "false", "CHROME_ISOLATION": isolation},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = list((initialized_archive / "archive" / "users").glob("*/snapshots/**/dom/output.html"))
    assert len(outputs) == 1, result.stdout + result.stderr
    assert ("issue1896=imported" in outputs[0].read_text()) == cookie_file_exists
    assert auth_file.read_bytes() == b""
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        assert db.execute("SELECT status FROM core_snapshot").fetchall() == [("sealed",)]
        assert db.execute("SELECT status FROM core_archiveresult WHERE plugin='dom'").fetchall() == [("succeeded",)]
    with use_archivebox_db(initialized_archive):
        hooks = Process.objects.filter(process_type=Process.TypeChoices.HOOK)
        assert hooks
        for hook in hooks:
            hook_env = hook.env
            assert not hook_env.get("AUTH_STORAGE_FILE")
            hook_name = Path(hook.cmd[0]).name
            # CrawlSetup runs before the snapshot persona is prepared. Only
            # snapshot hooks receive the isolated copy; setup uses the template.
            if isolation == "snapshot" and hook_name.startswith("on_Snapshot__"):
                expected_personas = (
                    Path(hook_env["TMP_DIR"])
                    / "personas"
                    / Path(hook_env["CRAWL_DIR"]).name
                    / "snapshots"
                    / Path(hook_env["SNAP_DIR"]).name
                    / ".persona"
                )
                assert hook_env["PERSONAS_DIR"] == str(expected_personas.resolve())
                expected_cookies = expected_personas / "Default" / "cookies.txt"
            else:
                expected_cookies = cookies_file
            assert hook_env["COOKIES_FILE"] == str(expected_cookies)
            # The crawl wait hook explicitly skips when each snapshot owns Chrome.
            assert hook.exit_code == (10 if isolation == "snapshot" and hook_name == "on_CrawlSetup__91_chrome_wait.js" else 0)


@pytest.mark.usefixtures("browser_runtime")
@pytest.mark.parametrize("cookie_file_exists", [True, False])
@pytest.mark.parametrize("absolute_path", [False, True], ids=["collection-relative", "absolute"])
@pytest.mark.django_db(transaction=True)
def test_add_with_collection_relative_cookies(initialized_archive, httpserver, cookie_file_exists, absolute_path):
    """Real hooks resolve relative paths against DATA_DIR and preserve absolute paths."""
    cookies_file = (
        initialized_archive.parent / f"{initialized_archive.name}-cookies.txt" if absolute_path else initialized_archive / "cookies.txt"
    )
    configured_path = str(cookies_file) if absolute_path else "cookies.txt"
    if cookie_file_exists:
        cookies_file.write_text(
            "# Netscape HTTP Cookie File\n127.0.0.1\tFALSE\t/\tFALSE\t2147483647\tissue1896\timported\n",
        )
    httpserver.expect_request("/").respond_with_data(
        "<html><title>Issue 1896</title><body><p>Collection cookie import regression: "
        "this page must still be archived when the optional cookie file is absent.</p>"
        '<output id="cookies"></output><script>document.getElementById("cookies").textContent = document.cookie;</script></body></html>',
        content_type="text/html",
    )
    run_archivebox_cmd(
        ["config", "--set", f"COOKIES_FILE={configured_path}"],
        cwd=initialized_archive,
        check=True,
    )
    result = run_archivebox_cmd(
        ["add", "--plugins=dom", httpserver.url_for("/").replace("localhost", "127.0.0.1")],
        cwd=initialized_archive,
        timeout=180,
        env={"CHROME_SANDBOX": "false"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    outputs = list((initialized_archive / "archive" / "users").glob("*/snapshots/**/dom/output.html"))
    assert len(outputs) == 1, result.stdout + result.stderr
    html = outputs[0].read_text()
    assert ("issue1896=imported" in html) == cookie_file_exists
    # Successful hooks remove temporary log files; their full diagnostics are
    # persisted on Process. Verify the actual launch record, not an obsolete
    # archive log path (failed hooks still retain those files).
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        launch_rows = db.execute("SELECT cmd, stderr FROM machine_process WHERE process_type='hook'").fetchall()
    launch_logs = [stderr for cmd, stderr in launch_rows if Path(json.loads(cmd)[0]).name == "on_CrawlSetup__90_chrome_launch.daemon.bg.js"]
    assert len(launch_logs) == 1
    logs = launch_logs[0]
    if cookie_file_exists:
        assert f"from {cookies_file}" in logs
    else:
        assert "Cookies file not found" in logs
        assert "continuing without cookie import" in logs
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        assert db.execute("SELECT status FROM core_snapshot").fetchall() == [("sealed",)]
        assert db.execute("SELECT status FROM core_archiveresult WHERE plugin='dom'").fetchall() == [("succeeded",)]
    with use_archivebox_db(initialized_archive):
        hooks = Process.objects.filter(process_type=Process.TypeChoices.HOOK)
        assert hooks
        for hook in hooks:
            assert hook.env["COOKIES_FILE"] == str(cookies_file)
            assert (hook.status, hook.exit_code) == ("exited", 0)
        assert all("COOKIES_FILE" not in env for env in hooks.values_list("env", flat=True))


@pytest.mark.parametrize("enabled_key", ["USE_CHROME", "CHROME_ENABLED"])
@pytest.mark.parametrize("startup_save", ["binary_sanitation", "host_refresh"])
def test_init_preserves_edited_use_chrome_before_startup_save(initialized_archive, enabled_key, startup_save):
    """Startup saves must not overwrite a newer file before config sync."""
    config_path = initialized_archive / "ArchiveBox.conf"
    config_path.write_text(config_path.read_text() + f"\n[SERVER_CONFIG]\n{enabled_key} = True\n")
    run_archivebox_cmd(
        ["config", "--set", f"WGET_BINARY={initialized_archive / 'removed-wget'}"]
        if startup_save == "binary_sanitation"
        else ["config", "--set", "TIMEOUT=37"],
        cwd=initialized_archive,
        check=True,
    )
    if startup_save == "host_refresh":
        with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
            db.execute("UPDATE machine_machine SET modified_at=?", [(datetime.now(timezone.utc) - timedelta(days=8)).isoformat()])
            db.commit()
    config_path.write_text(config_path.read_text().replace(f"{enabled_key} = True", f"{enabled_key} = False"))
    assert read_ini_config(config_path)[enabled_key] == "False"
    run_archivebox_cmd(["init"], cwd=initialized_archive, timeout=120, check=True)
    assert read_ini_config(config_path)[enabled_key] == "False"
    result = run_archivebox_cmd(["config", "--get", "CHROME_ENABLED"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    assert "CHROME_ENABLED = false" in result.stdout
