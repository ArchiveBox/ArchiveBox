#!/usr/bin/env python3
"""
Comprehensive tests for archivebox config command.
Verify config reads/writes ArchiveBox.conf file correctly.
"""

import json
import os
import sqlite3
from configparser import BasicInterpolation
from archivebox.tests.conftest import run_archivebox_cmd, run_python_cwd
from django_abx_config.configset import CaseConfigParser, read_ini_config
import pytest


@pytest.mark.parametrize(
    ("docker", "sandbox", "expected"),
    [("true", None, "false"), ("on", None, "false"), ("false", None, "true"), ("true", "true", "true"), ("false", "false", "false")],
)
def test_chrome_sandbox_config(initialized_archive, docker, sandbox, expected):
    env = {**os.environ, "IN_DOCKER": docker, "USE_COLOR": "False"}
    env.pop("CHROME_SANDBOX", None)
    if sandbox is not None:
        env["CHROME_SANDBOX"] = sandbox
    result = run_archivebox_cmd(["config", "--get", "CHROME_SANDBOX"], cwd=initialized_archive, env=env, replace_env=True)
    assert result.returncode == 0, result.stderr
    assert f"CHROME_SANDBOX = {expected}" in result.stdout


def test_chrome_sandbox_settings_default(initialized_archive):
    _, stderr, code = run_python_cwd(
        """
import os
os.environ.update(IN_DOCKER="true", CHROME_SANDBOX="true")
import django
django.setup()
from archivebox.config.common import config_field_metadata
from archivebox.machine.forms import MachineAdminForm
from archivebox.machine.models import Machine

form = MachineAdminForm(instance=Machine.current())
card = next(card for group in form.plugin_groups for card in group["plugins"] if card["name"] == "chrome")
field = next(field for field in card["config_fields"] if field["key"] == "CHROME_SANDBOX")
metadata = config_field_metadata(include_execution=True)["CHROME_SANDBOX"]
assert field["checked"] is True
assert (field["default"], metadata["default"], metadata["schema"]["default"]) == ("false", False, False), (field, metadata)
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr


def test_file_config_written_before_django_is_reconciled_at_startup(initialized_archive):
    stdout, stderr, code = run_python_cwd(
        """
from django.apps import apps
from archivebox.config.collection import write_config_file
from django_abx_config.configset import read_ini_config
from archivebox.config import CONSTANTS
assert not apps.ready
write_config_file({"TIMEOUT": "137"})
assert read_ini_config(CONSTANTS.CONFIG_FILE)["TIMEOUT"] == "137"
import django
django.setup()
from archivebox.machine.models import Machine
machine = Machine.current()
machine.refresh_from_db()
assert machine.config["TIMEOUT"] == "137"
assert read_ini_config(CONSTANTS.CONFIG_FILE)["TIMEOUT"] == "137"
print("reconciled")
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    assert "reconciled" in stdout
    assert "Unable to mirror file config to DB" not in stderr


def test_init_preserves_newer_machine_settings(initialized_archive):
    run_archivebox_cmd(["config", "--set", "TIMEOUT=123"], cwd=initialized_archive, check=True)
    # A different server can edit this Machine in the admin. Its local file
    # still contains the old value until this node starts again.
    _, stderr, code = run_python_cwd(
        """
import django
django.setup()
from django.utils import timezone
from archivebox.machine.models import Machine
machine = Machine.current()
Machine.objects.filter(pk=machine.pk).update(config={**machine.config, "TIMEOUT": "137"}, modified_at=timezone.now())
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    config_file = initialized_archive / "ArchiveBox.conf"
    assert read_ini_config(config_file)["TIMEOUT"] == "123"
    run_archivebox_cmd(["init", "--quick"], cwd=initialized_archive, check=True)
    assert read_ini_config(config_file)["TIMEOUT"] == "137"
    mtime = config_file.stat().st_mtime_ns
    run_archivebox_cmd(["init", "--quick"], cwd=initialized_archive, check=True)
    assert config_file.stat().st_mtime_ns == mtime


@pytest.mark.parametrize("legacy", [False, True])
def test_init_keeps_environment_secret_out_of_collection(isolated_data_dir, legacy):
    config_file = isolated_data_dir / "ArchiveBox.conf"
    if legacy:
        config_file.write_text("[SERVER_CONFIG]\nSECRET_KEY=existing-key\nTIMEOUT=137\n")
    run_archivebox_cmd(["init", "--quick"], cwd=isolated_data_dir, env={"SECRET_KEY": "only-in-this-process"}, check=True)
    assert "SECRET_KEY" not in config_file.read_text()
    with sqlite3.connect(isolated_data_dir / "index.sqlite3") as db:
        stored = [json.loads(row[0]) for row in db.execute("SELECT config FROM machine_machine")]
    assert stored
    if legacy:
        assert read_ini_config(config_file)["TIMEOUT"] == "137"
        assert all(config["_SECRET_KEY_DB"] and config["SECRET_KEY"] == "existing-key" and config["TIMEOUT"] == "137" for config in stored)
    else:
        assert all("SECRET_KEY" not in config and "_SECRET_KEY_DB" not in config for config in stored)


def test_blank_environment_secret_does_not_fall_back_to_db(initialized_archive):
    _, stderr, code = run_python_cwd(
        """
import os
os.environ["SECRET_KEY"] = ""
import django
django.setup()
""",
        cwd=initialized_archive,
    )
    assert code != 0
    assert "ImproperlyConfigured: The SECRET_KEY setting must not be empty." in stderr


@pytest.mark.parametrize("name", ["SECRET_KEY", "secret_key"])
def test_environment_secret_overrides_db_without_rewriting_settings(initialized_archive, name):
    config_file = initialized_archive / "ArchiveBox.conf"
    original = config_file.read_bytes()
    with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
        stored = json.loads(db.execute("SELECT config FROM machine_machine").fetchone()[0])
    assert stored["_SECRET_KEY_DB"]
    _, stderr, code = run_python_cwd(
        f"""
import os
os.environ[{name!r}] = "only-in-this-process"
import django
django.setup()
from django.conf import settings
from archivebox.machine.models import Machine
from archivebox.config.common import get_config
from archivebox.config import CONSTANTS
assert settings.SECRET_KEY == get_config().SECRET_KEY == "only-in-this-process"
assert "SECRET_KEY" not in CONSTANTS.CONFIG_FILE.read_text()
assert Machine.current().config["SECRET_KEY"] == {stored["SECRET_KEY"]!r}
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    assert config_file.read_bytes() == original


@pytest.mark.parametrize("legacy", [False, True])
def test_secret_key_moves_to_db_without_invalidating_login(initialized_archive, legacy):
    config_file = initialized_archive / "ArchiveBox.conf"
    with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
        stored = [json.loads(row[0]) for row in db.execute("SELECT config FROM machine_machine")]
    legacy_key = next(config["SECRET_KEY"] for config in stored if config.get("_SECRET_KEY_DB"))
    assert legacy_key and "SECRET_KEY" not in config_file.read_text()
    setup = """
import django
django.setup()
from django.conf import settings
from django.test import Client
from django.contrib.auth import get_user_model
from archivebox.machine.models import Machine
client = Client(HTTP_HOST="admin.archivebox.localhost:5797")
"""
    stdout, stderr, code = run_python_cwd(
        setup
        + """
get_user_model().objects.create_superuser(username="secret-test", password="secret-test-password")
response = client.post("/admin/login/", {"username": "secret-test", "password": "secret-test-password", "next": "/admin/"})
assert response.status_code == 302, response.content
assert client.get("/admin/").wsgi_request.user.is_authenticated
print(client.cookies[settings.SESSION_COOKIE_NAME].value)
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    cookie = stdout.strip().splitlines()[-1]
    # Leave the real authenticated session in place but restore the legacy storage layout.
    if legacy:
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            db.execute("UPDATE machine_machine SET config = '{}'")
        config_file.write_text(f"[SERVER_CONFIG]\nSECRET_KEY={legacy_key}\n")
    for args in (["config", "--set", "TIMEOUT=123"], ["init", "--quick"]):
        result = run_archivebox_cmd(args, cwd=initialized_archive)
        assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
        assert result.returncode == 0, result.stderr
        assert "SECRET_KEY" not in config_file.read_text()
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            stored = [json.loads(row[0]) for row in db.execute("SELECT config FROM machine_machine")]
        adopted = [config for config in stored if config.get("_SECRET_KEY_DB")]
        assert adopted and all(config["SECRET_KEY"] == legacy_key for config in adopted)
        stdout, stderr, code = run_python_cwd(
            setup
            + f"""
assert settings.SECRET_KEY == {legacy_key!r}
client.cookies[settings.SESSION_COOKIE_NAME] = {cookie!r}
assert client.get("/admin/").wsgi_request.user.is_authenticated
machine = Machine.current()
machine.config = {{"TIMEOUT": 124}}
machine.save(update_fields=["config"])
assert machine.config["SECRET_KEY"] == settings.SECRET_KEY
""",
            cwd=initialized_archive,
        )
        assert code == 0, stderr
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            db.execute("UPDATE machine_machine SET guid = 'previous-' || guid")


def test_secret_conversion_keeps_file_when_db_is_readonly_or_transaction_rolls_back(initialized_archive):
    config_file = initialized_archive / "ArchiveBox.conf"
    original = "[SERVER_CONFIG]\nSECRET_KEY=preserve-this-legacy-secret\n"
    for readonly in (True, False):
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            db.execute("UPDATE machine_machine SET config = '{}'")
        config_file.write_text(original)
        stdout, stderr, code = run_python_cwd(
            f"""
import django
django.setup()
from django.db import connection, transaction
from archivebox.machine.models import Machine
from archivebox.config.constants import CONSTANTS
if {readonly!r}:
    connection.close()
    connection.settings_dict["NAME"] = CONSTANTS.DATABASE_FILE.as_uri() + "?mode=ro"
    Machine.current()
else:
    with transaction.atomic():
        Machine.current()
        assert CONSTANTS.CONFIG_FILE.read_text() == {original!r}
        transaction.set_rollback(True)
assert CONSTANTS.CONFIG_FILE.read_text() == {original!r}
assert not any((value or {{}}).get("_SECRET_KEY_DB") for value in Machine.objects.values_list("config", flat=True))
""",
            cwd=initialized_archive,
        )
        assert code == 0, stderr
        if readonly:
            assert "keeping file (OperationalError)" in " ".join(stderr.split())
        assert config_file.read_text() == original


@pytest.mark.parametrize("failure", ["corrupt-db", "missing-table", "unwritable-file", "env-override"])
def test_secret_bootstrap_guards_use_real_files_and_environment(initialized_archive, failure):
    stdout, stderr, code = run_python_cwd(
        f"""
import os
import sqlite3
from pathlib import Path
from archivebox.config.common import get_config
from archivebox.config.collection import _write_file_if_changed
from archivebox.misc.db import load_db_secret
config = get_config(include_machine=False)
config_path = Path("ArchiveBox.conf")
original = config_path.read_bytes()
if {failure!r} == "unwritable-file":
    Path.cwd().chmod(0o500)
    try:
        assert not _write_file_if_changed("replacement")
        assert config_path.read_bytes() == original
    finally:
        Path.cwd().chmod(0o700)
else:
    if {failure!r} == "env-override":
        os.environ["SECRET_KEY"] = "explicit-process-secret"
    else:
        config.DATABASE_NAME = str(Path("unavailable.sqlite3").absolute())
        if {failure!r} == "corrupt-db":
            Path(config.DATABASE_NAME).write_bytes(b"not a SQLite database")
        else:
            sqlite3.connect(config.DATABASE_NAME).close()
    assert load_db_secret(config) is None
    assert config_path.read_bytes() == original
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    if failure in ("corrupt-db", "unwritable-file"):
        assert "Unable to" in stderr


def test_config_read_get_and_search_cover_core_plugin_alias_and_path_options(initialized_archive):
    """Exercise every read-only CLI branch against one unchanged collection."""
    result = run_archivebox_cmd(["config"], cwd=initialized_archive)
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert len(output) > 100
    assert "TIMEOUT" in output or "OUTPUT_PERMISSIONS" in output
    assert "DATA_DIR" in output
    assert output.count("\nDATA_DIR =") == 1
    assert str(initialized_archive) in output.replace("\n", "")
    assert "PERSONAS_DIR" in output
    assert output.count("\nPERSONAS_DIR =") == 1
    assert "SNAP_DIR" not in output
    assert "CRAWL_DIR" not in output

    data_dir = run_archivebox_cmd(["config", "--get", "DATA_DIR"], cwd=initialized_archive)
    assert isinstance(data_dir.stdout, str) and isinstance(data_dir.stderr, str)
    snap_dir = run_archivebox_cmd(["config", "--get", "SNAP_DIR"], cwd=initialized_archive)
    assert isinstance(snap_dir.stdout, str) and isinstance(snap_dir.stderr, str)

    assert data_dir.returncode == 0, data_dir.stderr
    assert "DATA_DIR" in data_dir.stdout
    assert str(initialized_archive) in data_dir.stdout.replace("\n", "")
    assert snap_dir.returncode != 0
    assert "SNAP_DIR =" not in snap_dir.stdout

    result = run_archivebox_cmd(
        ["config", "--get", "TIMEOUT"],
    )
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

    assert result.returncode == 0
    assert "TIMEOUT" in result.stdout

    for query, expected in (("TIMEOUT", "TIMEOUT"), ("wget", "WGET_BINARY"), ("URL_BLACK", "URL_DENYLIST")):
        result = run_archivebox_cmd(["config", "--search", query])
        assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
        assert result.returncode == 0, result.stderr
        assert expected in result.stdout, query


def test_config_rejects_readonly_runtime_unknown_and_malformed_keys(initialized_archive):
    """Each rejected input must fail through its own CLI validation branch."""
    data_dir = run_archivebox_cmd(
        ["config", "--set", f"DATA_DIR={initialized_archive / 'other'}"],
        cwd=initialized_archive,
    )
    assert isinstance(data_dir.stdout, str) and isinstance(data_dir.stderr, str)
    crawl_dir = run_archivebox_cmd(
        ["config", "--set", f"CRAWL_DIR={initialized_archive / 'crawl'}"],
        cwd=initialized_archive,
    )
    assert isinstance(crawl_dir.stdout, str) and isinstance(crawl_dir.stderr, str)

    assert data_dir.returncode != 0
    assert crawl_dir.returncode != 0
    content = (initialized_archive / "ArchiveBox.conf").read_text()
    assert "DATA_DIR" not in content
    assert "CRAWL_DIR" not in content

    result = run_archivebox_cmd(
        ["config", "--set", "TOTALLY_INVALID_KEY_XYZ=value"],
    )
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

    assert result.returncode != 0

    result = run_archivebox_cmd(
        ["config", "--set", "TIMEOUT"],
    )
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

    assert result.returncode != 0


@pytest.mark.parametrize(
    ("keys", "expected_failed"),
    [
        (["TIMEOUT", "NOT_A_REAL_KEY"], ["NOT_A_REAL_KEY"]),
        (["NOT_A_REAL_KEY", "TIMEOUT"], ["NOT_A_REAL_KEY"]),
        (["BOGUS_ONE", "TIMEOUT", "BOGUS_TWO"], ["BOGUS_ONE", "BOGUS_TWO"]),
    ],
)
def test_config_get_lists_only_unknown_keys_as_failed(initialized_archive, keys, expected_failed):
    """A valid key passed next to an unknown one must not be reported as failed."""
    result = run_archivebox_cmd(["config", "--get", *keys], cwd=initialized_archive)
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

    assert result.returncode != 0
    lines = [line.strip() for line in result.stdout.splitlines()]
    headers = [i for i, line in enumerate(lines) if "These options failed to get" in line]
    assert len(headers) == 1, result.stdout
    failed = [line for line in lines[headers[0] + 1 :] if line]
    assert failed == expected_failed


def test_config_set_preserves_url_allowlist_regex(initialized_archive):
    pattern = "^https://news[.]ycombinator[.]com[/?#]"
    result = run_archivebox_cmd(["config", "--set", f"URL_ALLOWLIST={pattern}"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    assert f"URL_ALLOWLIST={pattern}" in result.stdout
    assert read_ini_config(initialized_archive / "ArchiveBox.conf")["URL_ALLOWLIST"] == pattern
    for option in ("--get", "--search"):
        result = run_archivebox_cmd(["config", option, "URL_ALLOWLIST"], cwd=initialized_archive)
        assert result.returncode == 0, result.stderr
        assert pattern in result.stdout


def test_find_config_source_prefers_environment_plugins_over_machine(initialized_archive):
    from archivebox.config.common import _plugin_enabled_config_keys
    from archivebox.config.schema import SYSTEM_PLUGIN_NAMES

    name, key = next((name, key) for name, key in _plugin_enabled_config_keys().items() if name not in SYSTEM_PLUGIN_NAMES)
    run_archivebox_cmd(["config", "--set", f"{key}=False"], cwd=initialized_archive, check=True)
    command = (
        f"import json; from archivebox.config.common import get_config_with_sources; print(json.dumps(get_config_with_sources()[{key!r}]))"
    )
    for env, value, source in (
        ({"PLUGINS": name}, True, "Environment"),
        ({"PLUGINS": name, key: "False"}, False, "Environment"),
        ({"PLUGINS": "[]"}, False, "Machine"),
    ):
        result = run_archivebox_cmd(["manage", "shell", "-v", "0", "-c", command], cwd=initialized_archive, env=env)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"value": value, "source": source}


def test_config_set_update_get_preserves_other_keys(initialized_archive):
    """Exercise each write path against one real config, checking each transition."""
    result = run_archivebox_cmd(["config", "--set", "TIMEOUT=120"])
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    assert "TIMEOUT=120" in result.stdout
    config_file = initialized_archive / "ArchiveBox.conf"
    assert config_file.is_file()
    content = config_file.read_text()
    assert "TIMEOUT" in content and "120" in content
    assert "[" in content or "=" in content
    assert read_ini_config(config_file)["TIMEOUT"] == "120"

    result = run_archivebox_cmd(["config", "--set", "YTDLP_TIMEOUT=200"])
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    content = config_file.read_text()
    assert "TIMEOUT" in content
    assert "YTDLP_TIMEOUT" in content
    assert read_ini_config(config_file)["TIMEOUT"] == "120"
    assert read_ini_config(config_file)["YTDLP_TIMEOUT"] == "200"

    updated = run_archivebox_cmd(["config", "--set", "TIMEOUT=654"])
    assert isinstance(updated.stdout, str) and isinstance(updated.stderr, str)
    assert updated.returncode == 0, updated.stderr
    assert "TIMEOUT=654" in updated.stdout
    result = run_archivebox_cmd(["config", "--get", "TIMEOUT"])
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    assert "654" in result.stdout
    assert read_ini_config(config_file)["TIMEOUT"] == "654"
    assert read_ini_config(config_file)["YTDLP_TIMEOUT"] == "200"


def test_config_set_multiple_values_in_fresh_sections(initialized_archive):
    """Keep first writes into new sections distinct from updating existing keys."""
    result = run_archivebox_cmd(["config", "--set", "TIMEOUT=111", "YTDLP_TIMEOUT=222"])
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    config_file = initialized_archive / "ArchiveBox.conf"
    content = config_file.read_text()
    assert "111" in content
    assert "222" in content
    assert read_ini_config(config_file)["TIMEOUT"] == "111"
    assert read_ini_config(config_file)["YTDLP_TIMEOUT"] == "222"


def test_config_ignores_legacy_unknown_keys(tmp_path, initialized_archive):
    """Old ArchiveBox.conf keys should not prevent startup during upgrades."""
    (tmp_path / "ArchiveBox.conf").write_text(
        """
[ARCHIVING_CONFIG]
MAX_MEDIA_SIZE = "750m"

[SEARCH_BACKEND_CONFIG]
SEARCH_BACKEND_HOST_NAME = "sonic"
SEARCH_BACKEND_PASSWORD = "SecretPassword"
""",
    )

    result = run_archivebox_cmd(
        ["version", "--binaries=curl"],
    )
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

    assert result.returncode == 0, result.stderr
    assert "Extra inputs are not permitted" not in result.stderr


def test_inaccessible_config_file_is_ignored(tmp_path):
    private_dir = tmp_path / "private"
    private_dir.mkdir()
    config_file = private_dir / "ArchiveBox.conf"
    config_file.write_text("[SERVER_CONFIG]\nDEBUG = True\n")
    private_dir.chmod(0o000)
    try:
        assert read_ini_config(config_file) == {}
    finally:
        private_dir.chmod(0o700)


def test_config_file_preserves_literal_percent_templates(tmp_path):
    config_file = tmp_path / "ArchiveBox.conf"
    config_file.write_text("[ARCHIVING_CONFIG]\nYTDLP_OUTPUT_TEMPLATE = %(title)s.%(ext)s\n")

    assert read_ini_config(config_file)["YTDLP_OUTPUT_TEMPLATE"] == "%(title)s.%(ext)s"


@pytest.mark.parametrize("interpolation", [None, BasicInterpolation()])
def test_case_config_parser_accepts_parser_options_without_interpolating(interpolation):
    parser = CaseConfigParser({"TIMEOUT": "60"}, allow_no_value=True, delimiters=(":",), interpolation=interpolation)
    parser.read_string("[ARCHIVING_CONFIG]\nYTDLP_OUTPUT_TEMPLATE: %(title)s=100%\nONLY_NEW\n")

    assert dict(parser["ARCHIVING_CONFIG"]) == {
        "TIMEOUT": "60",
        "YTDLP_OUTPUT_TEMPLATE": "%(title)s=100%",
        "ONLY_NEW": None,
    }


@pytest.mark.parametrize("value", ["(uid=%(user)s)", "(cn=100%)", "(cn=%%)"])
def test_config_set_preserves_literal_percent_values(initialized_archive, value):
    """Writing, rewriting and mirroring to the DB must all keep "%" as typed (#1776)."""
    config_file = initialized_archive / "ArchiveBox.conf"

    result = run_archivebox_cmd(["config", "--set", f"LDAP_USER_FILTER={value}"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr or result.stdout
    assert read_ini_config(config_file)["LDAP_USER_FILTER"] == value

    # Updating another key in a later process rewrites the whole file.
    result = run_archivebox_cmd(["config", "--set", "TIMEOUT=137"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "Unable to" not in result.stderr
    assert read_ini_config(config_file)["LDAP_USER_FILTER"] == value

    stdout, stderr, code = run_python_cwd(
        """
import json
import django
django.setup()
from archivebox.machine.models import Machine
machine = Machine.current()
machine.refresh_from_db()
print(json.dumps([machine.config.get("LDAP_USER_FILTER"), machine.config.get("TIMEOUT")]))
""",
        cwd=initialized_archive,
    )
    assert code == 0, stderr
    assert "Unable to" not in stderr
    assert json.loads(stdout.splitlines()[-1]) == [value, "137"]


def test_ytdlp_args_env_var_aliases(initialized_archive, tmp_path):
    """Legacy YOUTUBEDL_ARGS / YTDLP_EXTRA_ARGS env vars resolve to canonical YTDLP_ARGS_EXTRA.

    Regression test for https://github.com/ArchiveBox/ArchiveBox/issues/1613.
    The alias lives in the ytdlp plugin config schema (abx-plugins x-aliases);
    if the pinned package ships a schema without the alias, the env var is silently ignored.
    """
    env = {"YOUTUBEDL_ARGS": '["--restrict-filenames"]'}

    result = run_archivebox_cmd(["config", "--get", "YOUTUBEDL_ARGS"], cwd=initialized_archive, env=env)
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    assert "YTDLP_ARGS_EXTRA =" in result.stdout, result.stdout
    assert "--restrict-filenames" in result.stdout, result.stdout

    result = run_archivebox_cmd(
        ["config", "--get", "YTDLP_EXTRA_ARGS"],
        cwd=initialized_archive,
        env={"YTDLP_EXTRA_ARGS": '["--limit-rate=10M"]'},
    )
    assert isinstance(result.stdout, str) and isinstance(result.stderr, str)
    assert result.returncode == 0, result.stderr
    assert "YTDLP_ARGS_EXTRA =" in result.stdout, result.stdout
    assert "--limit-rate=10M" in result.stdout, result.stdout


class TestConfigCLI:
    """Test the CLI interface for config command."""

    def test_cli_help(self, tmp_path, initialized_archive):
        """Test that --help works for config command."""

        result = run_archivebox_cmd(
            ["config", "--help"],
        )
        assert isinstance(result.stdout, str) and isinstance(result.stderr, str)

        assert result.returncode == 0
        assert "--get" in result.stdout
        assert "--set" in result.stdout


@pytest.mark.parametrize("queue_add", [False, True])
def test_external_binary_survives_config_read_and_queued_add(initialized_archive, queue_add):
    """A real external executable must survive the file/DB config mirror."""
    import shutil
    from pathlib import Path

    node = shutil.which("node")
    assert node, "The CLI test runtime requires Node"
    binary = str(Path(node).resolve())
    result = run_archivebox_cmd(["config", "--set", f"NODE_BINARY={binary}"], cwd=initialized_archive)
    assert result.returncode == 0, result.stderr
    commands = [["config", "--get", "NODE_BINARY"]]
    if queue_add:
        commands.append(["add", "--bg", "--plugins=[]", "https://example.test/external-binary"])
    for args in commands:
        result = run_archivebox_cmd(args, cwd=initialized_archive)
        assert result.returncode == 0, result.stderr
        assert binary in (initialized_archive / "ArchiveBox.conf").read_text()
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            configs = [json.loads(row[0]) for row in db.execute("SELECT config FROM machine_machine")]
        assert any(config.get("NODE_BINARY") == binary for config in configs)
    if queue_add:
        with sqlite3.connect(initialized_archive / "index.sqlite3") as db:
            rows = db.execute("SELECT urls FROM crawls_crawl").fetchall()
        assert rows == [("https://example.test/external-binary",)]
        result = run_archivebox_cmd(["config", "--get", "NODE_BINARY"], cwd=initialized_archive)
        assert result.returncode == 0, result.stderr
        assert binary in result.stdout.replace("\n", "")
