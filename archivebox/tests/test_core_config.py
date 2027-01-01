import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from archivebox.config import CONSTANTS


def test_config_helpers_load_without_constructing_plugin_models(tmp_path):
    from archivebox.tests.conftest import run_python_cwd

    stdout, stderr, code = run_python_cwd(
        """
import sys
from typing import get_type_hints
from archivebox.config.common import get_config, parse_delete_after
assert parse_delete_after("1h").total_seconds() == 3600
assert "pydantic" not in sys.modules
assert "abx_dl.catalog" not in sys.modules
config = get_config(overrides={"TIMEOUT": "31"}, include_machine=False)
from archivebox.config.common import ArchiveBoxConfig, ArchiveBoxBaseConfig
assert get_type_hints(get_config)["return"] is ArchiveBoxBaseConfig
assert type(config) is ArchiveBoxConfig
assert ArchiveBoxConfig.model_validate_json(config.model_dump_json()).TIMEOUT == 31
""",
        cwd=tmp_path,
    )
    assert code == 0, (stdout, stderr)


def test_sonic_dir_is_allowed_inside_data_dir():
    assert "sonic" in CONSTANTS.ALLOWED_IN_DATA_DIR


def test_default_secret_uses_one_random_read_and_preserves_explicit_keys():
    import sys

    from archivebox.config.common import ArchiveBoxConfig

    reads = []

    def profile(frame, event, function):
        if event == "c_call" and function is os.urandom:
            reads.append(function)

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        first = ArchiveBoxConfig().SECRET_KEY
    finally:
        sys.setprofile(previous)
    assert len(reads) == 1
    assert len(first) == 50
    assert first.isascii()
    assert first != ArchiveBoxConfig().SECRET_KEY
    assert ArchiveBoxConfig(SECRET_KEY=first).SECRET_KEY == first


def test_distributed_sonic_config_uses_canonical_password():
    import tomllib

    from abx_plugins.plugins.search_backend_sonic.daemon import load_sonic_config

    config_path = Path(__file__).resolve().parents[2] / "etc" / "sonic.cfg"
    config = tomllib.loads(config_path.read_text())
    assert config["channel"]["auth_password"] == "${env.SEARCH_BACKEND_SONIC_PASSWORD}"
    for key in ("SEARCH_BACKEND_SONIC_PASSWORD", "SEARCH_BACKEND_PASSWORD", "SONIC_PASSWORD"):
        resolved = load_sonic_config({key: "test-sonic-password"})
        assert resolved.SEARCH_BACKEND_SONIC_PASSWORD == "test-sonic-password"
    resolved = load_sonic_config(
        {
            "SEARCH_BACKEND_SONIC_PASSWORD": "canonical-password",
            "SEARCH_BACKEND_PASSWORD": "legacy-password",
        },
    )
    assert resolved.SEARCH_BACKEND_SONIC_PASSWORD == "canonical-password"


def test_source_config_reuses_the_active_collection_signing_key():
    from django.conf import settings
    from archivebox.config.common import load_source_config

    os.environ.pop("SECRET_KEY", None)
    CONSTANTS.CONFIG_FILE.write_text("[SERVER_CONFIG]\n")
    assert load_source_config().SECRET_KEY == settings.SECRET_KEY
    assert load_source_config().SECRET_KEY == settings.SECRET_KEY

    os.environ["SECRET_KEY"] = "explicit-source-key"
    assert load_source_config().SECRET_KEY == "explicit-source-key"


def test_runtime_config_model_is_separate_from_source_loading():
    from pydantic_settings import BaseSettings
    from archivebox.config.common import ArchiveBoxConfig, ArchiveBoxSourceSettings, get_all_configs

    previous_timeout = os.environ.get("TIMEOUT")
    try:
        os.environ["TIMEOUT"] = "1"
        assert ArchiveBoxSourceSettings().TIMEOUT == 1
        assert ArchiveBoxConfig().TIMEOUT != 1
        assert get_all_configs()["ARCHIVING_CONFIG"]["TIMEOUT"] == 1
        assert not issubclass(ArchiveBoxConfig, BaseSettings)
        assert issubclass(ArchiveBoxSourceSettings, BaseSettings)
    finally:
        if previous_timeout is None:
            os.environ.pop("TIMEOUT", None)
        else:
            os.environ["TIMEOUT"] = previous_timeout


def test_runtime_config_validation_matches_source_model_validation():
    from archivebox.config.common import ArchiveBoxConfig, ArchiveBoxSourceSettings

    payload = ArchiveBoxConfig().model_dump(mode="json")
    payload.update(
        {
            "TIMEOUT": "17",
            "CHROME_ARGS": ["--headless", "--no-sandbox"],
            "ABXPKG_LIB_DIR": "./lib-from-resolved-validation",
        },
    )

    normally_validated = ArchiveBoxSourceSettings.model_validate(payload)
    # The pure model has no sources. Give it the same effective input, including
    # the per-worker paths and service URLs supplied by the test environment.
    from archivebox.config.common import _environment_config

    resolved_validated = ArchiveBoxConfig.model_validate({**payload, **_environment_config()})

    assert resolved_validated.model_dump(mode="json") == normally_validated.model_dump(mode="json")
    assert resolved_validated.model_fields_set == normally_validated.model_fields_set


def test_runtime_config_validation_preserves_source_model_errors():
    from archivebox.config.common import ArchiveBoxConfig, ArchiveBoxSourceSettings

    with pytest.raises(ValidationError) as normal_error:
        ArchiveBoxSourceSettings.model_validate({"TIMEOUT": "not-an-integer"})
    with pytest.raises(ValidationError) as resolved_error:
        ArchiveBoxConfig.model_validate({"TIMEOUT": "not-an-integer"})

    assert resolved_error.value.errors(include_url=False) == normal_error.value.errors(include_url=False)


def test_string_config_values_are_decoded_at_one_boundary():
    from archivebox.config.common import ArchiveBoxConfig
    from django_abx_config.configset import decode_config_inputs

    decoded = decode_config_inputs(
        ArchiveBoxConfig,
        {
            "CHROME_ARGS": '["--headless", "--no-sandbox"]',
            "UNKNOWN_COMPLEX": '{"source": "plugin"}',
        },
        decode_unknown_json=True,
    )

    assert decoded["CHROME_ARGS"] == ["--headless", "--no-sandbox"]
    assert decoded["UNKNOWN_COMPLEX"] == {"source": "plugin"}


def test_repeated_config_loads_see_every_env_and_config_file_edit():
    from archivebox.config.common import ArchiveBoxSourceSettings, get_config, load_source_config

    # A fixed key keeps the random SECRET_KEY default out of the equality checks.
    os.environ["SECRET_KEY"] = "fixed-secret-for-config-equality"
    config_file = CONSTANTS.CONFIG_FILE

    def assert_loaded(timeout: int, chrome_args: list[str]) -> None:
        loaded = load_source_config()
        assert loaded.model_dump(mode="json") == ArchiveBoxSourceSettings().model_dump(mode="json")
        assert (loaded.TIMEOUT, loaded["CHROME_ARGS"]) == (timeout, chrome_args)
        for resolve_plugins in (False, True, True):
            resolved = get_config(include_machine=False, resolve_plugins=resolve_plugins)
            assert (resolved.TIMEOUT, resolved["CHROME_ARGS"]) == (timeout, chrome_args)
            resolved["CHROME_ARGS"].append("--mutated-by-caller")
        # Callers own their result; mutating it must not leak into later loads.
        loaded["CHROME_ARGS"].append("--mutated-by-caller")

    config_file.write_text('[ARCHIVING_CONFIG]\nTIMEOUT = 11\nCHROME_ARGS = ["--from-file-a"]\n')
    assert_loaded(11, ["--from-file-a"])

    # Same size and same mtime: only the content changed, which must still be seen.
    original_stat = config_file.stat()
    config_file.write_text('[ARCHIVING_CONFIG]\nTIMEOUT = 22\nCHROME_ARGS = ["--from-file-b"]\n')
    os.utime(config_file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert config_file.stat().st_size == original_stat.st_size
    assert_loaded(22, ["--from-file-b"])

    os.environ["TIMEOUT"] = "33"
    os.environ["CHROME_ARGS"] = '["--from-env"]'
    assert_loaded(33, ["--from-env"])

    os.environ["archivebox_database_port"] = "5444"
    os.environ["DATABASE_PORT"] = "5433"
    assert load_source_config().DATABASE_PORT == ArchiveBoxSourceSettings().DATABASE_PORT == 5444
    del os.environ["archivebox_database_port"]
    del os.environ["DATABASE_PORT"]

    del os.environ["TIMEOUT"]
    del os.environ["CHROME_ARGS"]
    assert_loaded(22, ["--from-file-b"])

    config_file.unlink()
    assert_loaded(ArchiveBoxSourceSettings.model_fields["TIMEOUT"].default, ArchiveBoxSourceSettings()["CHROME_ARGS"])


def test_unchanged_config_file_reuses_recent_read(tmp_path):
    import sys
    import time

    from django_abx_config.configset import read_ini_config

    path = tmp_path / "ArchiveBox.conf"
    path.write_text("[ARCHIVING_CONFIG]\nTIMEOUT = 71\n")
    assert read_ini_config(path) == {"TIMEOUT": "71"}
    opens = []

    def profile(_frame, event, function):
        if event == "c_call" and function is open:
            opens.append(function)

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        first = read_ini_config(path)
        first["TIMEOUT"] = "mutated"
        assert read_ini_config(path) == {"TIMEOUT": "71"}
        assert not opens
        time.sleep(1.05)
        assert read_ini_config(path) == {"TIMEOUT": "71"}
        assert len(opens) == 1
    finally:
        sys.setprofile(previous)


def test_resolving_scoped_config_does_not_mutate_process_environment(tmp_path):
    from archivebox.config.common import get_config

    active_lib_dir = tmp_path / "active-lib"
    stale_lib_dir = tmp_path / "stale-lib"
    previous_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
    try:
        os.environ["ABXPKG_LIB_DIR"] = str(active_lib_dir)
        saved = f"[GENERAL_CONFIG]\nABXPKG_LIB_DIR = {stale_lib_dir}\n"
        CONSTANTS.CONFIG_FILE.write_text(saved)

        resolved = get_config(include_machine=False, resolve_plugins=False)

        assert resolved.ABXPKG_LIB_DIR == active_lib_dir
        frozen = get_config(include_machine=False, resolve_plugins=False, include_env=False)
        assert frozen.ABXPKG_LIB_DIR == stale_lib_dir
        assert CONSTANTS.CONFIG_FILE.read_text() == saved
        assert os.environ["ABXPKG_LIB_DIR"] == str(active_lib_dir)
    finally:
        if previous_lib_dir is None:
            os.environ.pop("ABXPKG_LIB_DIR", None)
        else:
            os.environ["ABXPKG_LIB_DIR"] = previous_lib_dir


@pytest.mark.parametrize("key", ["COOKIES_FILE", "AUTH_STORAGE_FILE", "WGET_COOKIES_FILE", "YTDLP_COOKIES_FILE", "GALLERYDL_COOKIES_FILE"])
def test_cookie_paths_remain_collection_relative_after_runtime_overlays(key, tmp_path):
    from archivebox.config.common import ArchiveBoxConfig

    config = ArchiveBoxConfig.model_validate({key: "auth/cookies.txt"})
    assert str(config[key]) == str(CONSTANTS.DATA_DIR / "auth/cookies.txt")
    runtime = config.for_crawl_runtime(runtime_overrides={key: "other/cookies.txt"})
    assert runtime[key] == str(CONSTANTS.DATA_DIR / "other/cookies.txt")
    absolute = tmp_path / "absolute-cookies.txt"
    config = ArchiveBoxConfig.model_validate({key: str(absolute)})
    assert str(config[key]) == str(absolute)


@pytest.mark.parametrize("key", ["COOKIES_FILE", "AUTH_STORAGE_FILE"])
@pytest.mark.parametrize("value", ["", "  ", None])
def test_empty_cookie_path_disables_import(key, value):
    from archivebox.config.common import ArchiveBoxConfig

    config = ArchiveBoxConfig(**{key: value})
    assert config[key] is None
    assert key not in config.for_crawl_runtime()


def test_cookie_runtime_path_preserves_configured_symlink(tmp_path):
    from archivebox.config.common import ArchiveBoxConfig

    export = tmp_path / "export.txt"
    export.write_text("# Netscape HTTP Cookie File\n")
    configured = tmp_path / "cookies.txt"
    configured.symlink_to(export)
    config = ArchiveBoxConfig(COOKIES_FILE=configured)
    assert str(config.COOKIES_FILE) == str(configured)
    runtime = config.for_crawl_runtime()
    assert runtime["COOKIES_FILE"] == str(configured)
    assert Path(runtime["COOKIES_FILE"]).read_bytes() == export.read_bytes()


def test_plugin_config_reuses_results_when_only_core_inputs_are_mirrored():
    import sys

    from archivebox.config.common import get_config

    base = get_config(include_machine=False)
    resolutions = []

    def profile(frame, event, _arg):
        if event == "call" and frame.f_code.co_name == "resolve_plugin_configs":
            resolutions.append(frame.f_code.co_name)

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        mirrored = get_config(include_machine=False, overrides={"SECRET_KEY": base.SECRET_KEY})
        repeated = get_config(include_machine=False)
    finally:
        sys.setprofile(previous)
    assert mirrored.model_dump(mode="json") == repeated.model_dump(mode="json")
    assert not resolutions


def test_plugin_placeholders_still_follow_core_config_changes():
    from archivebox.config.common import get_config

    os.environ["WGET_USER_AGENT"] = "agent-{SECRET_KEY}"
    first = get_config(include_machine=False, overrides={"SECRET_KEY": "first-config-key"})
    second = get_config(include_machine=False, overrides={"SECRET_KEY": "second-config-key"})
    assert first["WGET_USER_AGENT"] == "agent-first-config-key"
    assert second["WGET_USER_AGENT"] == "agent-second-config-key"


def test_atomic_write_preserves_permissions_without_plugin_resolution(tmp_path):
    import json
    import stat
    import sys

    from archivebox.misc.system import atomic_write

    resolutions = []

    def profile(frame, event, _arg):
        if event == "call" and frame.f_code.co_name == "resolve_plugin_configs":
            resolutions.append(frame.f_code.co_name)

    path = tmp_path / "config.json"
    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        atomic_write(path, {"setting": ["preserved"]}, overrides={"OUTPUT_PERMISSIONS": "600"})
        assert json.loads(path.read_text()) == {"setting": ["preserved"]}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        atomic_write(path, b"updated", overrides={"OUTPUT_PERMISSIONS": "640"})
        assert path.read_bytes() == b"updated"
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
    finally:
        sys.setprofile(previous)
    assert not resolutions


def test_unix_socket_capability_probe_preserves_another_process_socket():
    import socket
    import tempfile

    from archivebox.config.paths import tmp_dir_socket_path_is_short_enough
    from archivebox.tests.conftest import run_python_cwd

    with tempfile.TemporaryDirectory(prefix="abx-", dir="/tmp") as directory:
        path = Path(directory)
        assert tmp_dir_socket_path_is_short_enough(path)
        existing = path / ".test_socket.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.settimeout(3)
            listener.bind(str(existing))
            listener.listen(1)
            stdout, stderr, code = run_python_cwd(
                """
from pathlib import Path
from archivebox.config.paths import assert_dir_can_contain_unix_sockets
assert assert_dir_can_contain_unix_sockets(Path.cwd())
""",
                path,
            )
            assert code == 0, stdout + stderr
            assert list(path.iterdir()) == [existing]

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(existing))
                with listener.accept()[0] as connection:
                    client.sendall(b"ok")
                    assert connection.recv(2) == b"ok"


def test_environment_wins_over_constructor_file_and_aliases():
    from archivebox.config.common import ArchiveBoxSourceSettings, get_config, load_source_config

    CONSTANTS.CONFIG_FILE.write_text("[DATABASE_CONFIG]\nARCHIVEBOX_DATABASE_PORT = 5433\n")
    os.environ["DATABASE_PORT"] = "5455"
    os.environ["TIMEOUT"] = "42"
    os.environ.update(SAVE_WGET="false", PLUGINS="wget")
    assert ArchiveBoxSourceSettings(TIMEOUT=31).TIMEOUT == 42
    assert ArchiveBoxSourceSettings(ARCHIVEBOX_DATABASE_PORT=5411).DATABASE_PORT == 5455
    assert ArchiveBoxSourceSettings()["WGET_ENABLED"] is False
    assert load_source_config()["WGET_ENABLED"] is False
    assert ArchiveBoxSourceSettings().DATABASE_PORT == 5455
    assert load_source_config().DATABASE_PORT == 5455
    assert get_config(include_machine=False, overrides={"ARCHIVEBOX_DATABASE_PORT": 5444}).DATABASE_PORT == 5455
    assert get_config(overrides={"ARCHIVEBOX_DATABASE_PORT": 5432, "TIMEOUT": 33}, include_machine=False).TIMEOUT == 42
