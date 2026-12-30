"""
Unit tests for machine module models: Machine, NetworkInterface, Binary, Process.

Tests cover:
1. Machine model creation and current() method
2. NetworkInterface model and network detection
3. Binary model lifecycle
4. Process model lifecycle and hierarchy
5. JSONL serialization/deserialization
6. Manager methods
7. Process tracking methods (replacing pid_utils)
"""

from archivebox.tests import require, user_manager
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from textwrap import dedent

import pytest
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone

from django_machine_process.models import MACHINE_RECHECK_INTERVAL, PID_REUSE_WINDOW, PROCESS_TIMEOUT_GRACE, get_current_pid_namespace
from archivebox.machine.models import (
    Machine,
    NetworkInterface,
    Binary,
    Process,
    PROCESS_PID_NAMESPACE_KEY,
)
from archivebox.tests.conftest import install_real_binary, resolve_abxpkg_binary_env

pytestmark = pytest.mark.django_db(transaction=True)


def _current_process_started_at():
    import psutil

    return datetime.fromtimestamp(
        psutil.Process(os.getpid()).create_time(),
        tz=timezone.get_current_timezone(),
    )


def _spawn_blocked_process(binary_abspath: str):
    import psutil

    process = subprocess.Popen(
        [binary_abspath, "-c", "print('READY', flush=True); input()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline() == "READY\n"
    started_at = datetime.fromtimestamp(
        psutil.Process(process.pid).create_time(),
        tz=timezone.get_current_timezone(),
    )
    return process, started_at


def _reaped_process_identity(binary_abspath: str) -> tuple[int, datetime]:
    process, started_at = _spawn_blocked_process(binary_abspath)
    assert process.stdin is not None
    process.stdin.write("\n")
    process.stdin.flush()
    assert process.wait(timeout=5) == 0
    return process.pid, started_at


def _reset_machine_model_caches():
    import archivebox.machine.models as models

    models.Machine._current = None
    models.NetworkInterface._current = None
    models.Process._current = None


@pytest.fixture(autouse=True)
def reset_machine_model_caches():
    _reset_machine_model_caches()
    yield
    _reset_machine_model_caches()


@pytest.fixture
def machine():
    return Machine.current()


@pytest.fixture
def binary(machine):
    from archivebox.tests.conftest import install_real_binary

    return install_real_binary("python", machine=machine)


@pytest.fixture
def process(machine, binary, tmp_path):
    return Process.objects.create(
        machine=machine,
        binary=binary,
        cmd=[binary.abspath, "--version"],
        pwd=str(tmp_path),
    )


@pytest.fixture
def live_process_identity_factory(binary):
    processes = []

    def spawn() -> tuple[int, datetime]:
        process, started_at = _spawn_blocked_process(binary.abspath)
        processes.append(process)
        return process.pid, started_at

    yield spawn
    for process in processes:
        if process.poll() is None:
            assert process.stdin is not None
            process.stdin.write("\n")
            process.stdin.flush()
            assert process.wait(timeout=5) == 0


@pytest.fixture
def cleanup_paths():
    paths: list[Path] = []
    yield paths
    for path in reversed(paths):
        path.unlink(missing_ok=True)


class TestMachineModel:
    """Test the Machine model."""

    def test_machine_config_save_heals_json_encoded_string_values(self, machine):
        machine.config = {
            "EXTRA_CONTEXT": 'prefix "inner" suffix',
            "USER_AGENT": '"ArchiveBox \\"Quoted\\" Agent"',
        }
        machine.save(update_fields=["config"])

        machine.refresh_from_db()

        assert machine.config["EXTRA_CONTEXT"] == 'prefix "inner" suffix'
        assert machine.config["USER_AGENT"] == 'ArchiveBox "Quoted" Agent'

    def test_machine_current_creates_machine(self):
        """Machine.current() should create a machine if none exists."""
        machine = Machine.current()

        assert machine is not None
        assert machine.id is not None
        assert machine.guid is not None
        assert machine.hostname == os.uname().nodename
        assert machine.os_family in ["linux", "darwin", "windows", "freebsd"]

    def test_machine_current_returns_cached(self):
        """Machine.current() should return cached machine within recheck interval."""
        machine1 = Machine.current()
        machine2 = Machine.current()

        assert machine1.id == machine2.id

    def test_machine_current_does_not_refresh_after_interval(self):
        """A long-lived process must not turn a cached machine read into writes."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        machine1 = Machine.current()
        machine1.modified_at = timezone.now() - timedelta(seconds=MACHINE_RECHECK_INTERVAL + 1)
        with CaptureQueriesContext(connection) as queries:
            machine2 = Machine.current()
            assert Machine.current() is machine1
        assert machine2 is machine1
        assert list(queries) == []

    def test_machine_config_save_updates_cache_without_reinitializing(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        cached = Machine.current()
        edited = Machine.objects.get(pk=cached.pk)
        edited.config = {**edited.config, "USER_AGENT": "read-only-machine-test"}
        edited.save(update_fields=["config"])
        with CaptureQueriesContext(connection) as queries:
            current = Machine.current()
        assert current is cached
        assert current.config is not None
        assert current.config["USER_AGENT"] == "read-only-machine-test"
        assert list(queries) == []

    @pytest.mark.parametrize("registered_in_this_process", [False, True])
    def test_machine_current_readonly_sees_committed_config(self, registered_in_this_process):
        """Web config reads see DB edits even before their file mirror succeeds."""
        import archivebox.machine.models as models
        from archivebox.config import CONSTANTS

        registered = Machine.current()
        if not registered_in_this_process:
            models.Machine._current = None

        first = Machine.current_readonly()
        assert first is not None and first.pk == registered.pk

        # Another process commits the edit, then rewrites ArchiveBox.conf.
        Machine.objects.filter(pk=registered.pk).update(config={**(registered.config or {}), "USER_AGENT": "edited-elsewhere"})
        current = require(Machine.current_readonly())
        assert current.config is not None
        assert current.config["USER_AGENT"] == "edited-elsewhere"
        CONSTANTS.CONFIG_FILE.write_text("[GENERAL_CONFIG]\nUSER_AGENT = edited-elsewhere\n", encoding="utf-8")
        current = require(Machine.current_readonly())
        assert current.config is not None
        assert current.config["USER_AGENT"] == "edited-elsewhere"

        edited = Machine.objects.get(pk=registered.pk)
        edited.config = {**edited.config, "USER_AGENT": "edited-here"}
        edited.save(update_fields=["config"])
        current = require(Machine.current_readonly())
        assert current.config is not None
        assert current.config["USER_AGENT"] == "edited-here"

    def test_add_requests_see_machine_config_committed_by_another_process(self, client, machine):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.urls import reverse
        from archivebox.config.common import get_request_config
        from archivebox.personas.models import Persona
        import archivebox.machine.models as models

        user = user_manager().create_superuser(username="machine-config-reader", password="testpassword")
        Persona.get_or_create_default()
        alternative = Persona.get_or_create_named("Research")
        alternative.config = {"TIMEOUT": 63}
        alternative.save(update_fields=["config"])
        client.force_login(user)
        first = client.get(reverse("add"), HTTP_HOST="admin.archivebox.localhost:5797")
        assert first.status_code == 200
        # Registration happens at startup. Requests read committed settings
        # without replacing the process's cached Machine instance.
        assert models.Machine._current is machine
        footer = "Machine config committed outside the web process"
        assert first.context["FOOTER_INFO"] != footer

        updated = subprocess.run(
            [
                "uv",
                "run",
                "--no-project",
                "--active",
                "python",
                "-c",
                "import json,sqlite3,sys; "
                "db=sqlite3.connect(sys.argv[1]); "
                "config=json.loads(db.execute('SELECT config FROM machine_machine WHERE guid=?', (sys.argv[2],)).fetchone()[0]); "
                "config['FOOTER_INFO']=sys.argv[3]; "
                "db.execute('UPDATE machine_machine SET config=? WHERE guid=?', (json.dumps(config),sys.argv[2])); "
                "db.commit(); db.close()",
                str(connection.settings_dict["NAME"]),
                machine.guid,
                footer,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert updated.returncode == 0, updated.stderr
        assert Machine.objects.get(pk=machine.pk).config["FOOTER_INFO"] == footer
        with CaptureQueriesContext(connection) as request_queries:
            second = client.get(reverse("add"), {"persona": "Research"}, HTTP_HOST="admin.archivebox.localhost:5797")
        machine_reads = [
            row["sql"] for row in request_queries if row["sql"].startswith("SELECT") and 'FROM "machine_machine"' in row["sql"]
        ]
        assert len(machine_reads) == 1, machine_reads
        persona_configs = second.context["persona_config_map"]
        assert persona_configs["Research"]["effective_config"]["TIMEOUT"] == 63
        assert second.status_code == 200
        assert second.context["FOOTER_INFO"] == footer
        newer_footer = "Machine config committed after the request resolved"
        Machine.objects.filter(pk=machine.pk).update(config={**(machine.config or {}), "FOOTER_INFO": newer_footer})
        # Template/context consumers still reuse this request's resolved config.
        with CaptureQueriesContext(connection) as queries:
            assert get_request_config(second.wsgi_request).FOOTER_INFO == footer
            assert get_request_config(second.wsgi_request, resolve_plugins=True).FOOTER_INFO == footer
        assert list(queries) == []

        third = client.get(reverse("add"), HTTP_HOST="admin.archivebox.localhost:5797")
        assert third.status_code == 200
        assert third.context["FOOTER_INFO"] == newer_footer

    @pytest.mark.parametrize("fields", [None, ("id",)])
    def test_machine_current_readonly_preserves_guid_preference(self, machine, fields):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from archivebox.config.paths import get_native_machine_guid

        native_guid = get_native_machine_guid()
        legacy = None
        # Minimal containers may have no OS machine ID. Exercise their absent
        # fallback too; where one exists, use that real legacy identity.
        if native_guid:
            assert native_guid != machine.guid
            values = Machine.objects.filter(pk=machine.pk).values().get()
            values.pop("id")
            values.update(guid=native_guid, os_arch=machine.os_arch.upper())
            legacy = Machine.objects.create(**values)

        with CaptureQueriesContext(connection) as queries:
            preferred = Machine.current_readonly(fields=fields)
            assert preferred is not None and preferred.pk == machine.pk
            assert preferred.guid == machine.guid
        assert len(queries) == 1
        if fields is not None:
            assert queries[0]["sql"].split(" FROM ")[0] == 'SELECT "machine_machine"."id", "machine_machine"."guid"'
            assert {"config", "stats", "hostname"} <= preferred.get_deferred_fields()
        else:
            assert not preferred.get_deferred_fields()

        Machine.objects.filter(pk=machine.pk).delete()
        with CaptureQueriesContext(connection) as queries:
            fallback = Machine.current_readonly(fields=fields)
            if legacy is not None:
                assert fallback is not None and fallback.pk == legacy.pk
                assert fallback.guid == native_guid
            else:
                assert fallback is None
        assert len(queries) == 1

    def test_machine_current_recreates_stale_cached_row(self):
        """Machine.current() should recreate the cached machine if the row was deleted."""
        import archivebox.machine.models as models

        machine1 = Machine.current()
        machine1_id = machine1.id
        machine1_guid = machine1.guid

        machine1.delete()
        models.Machine._current = machine1

        machine2 = Machine.current()

        assert machine1_id != machine2.id
        assert machine1_guid == machine2.guid

    def test_machine_from_jsonl_update(self, hermetic_lib_dir):
        """Machine.from_json() should update machine config."""
        Machine.current()  # Ensure machine exists
        install_real_binary("wget", binproviders="env,apt,brew")
        resolve_abxpkg_binary_env(hermetic_lib_dir, "wget")
        wget_path = hermetic_lib_dir / "env" / "bin" / "wget"
        assert wget_path.is_symlink()
        record = {
            "config": {
                "WGET_BINARY": str(wget_path),
            },
        }

        result = Machine.from_json(record)

        assert result is not None
        assert result.config is not None
        assert result.config.get("WGET_BINARY") == str(wget_path)

    def test_machine_from_jsonl_drops_invalid_binary_paths_keeps_mirror(self, hermetic_lib_dir):
        """Machine.from_json() drops invalid binary paths but mirrors other keys.

        ``Machine.config`` mirrors ``ArchiveBox.conf`` (non-binary user config
        keys live alongside derived binary state), so non-binary keys in the
        import survive. Only ``_BINARY`` paths get validated/dropped on import.
        """
        Machine.current()  # Ensure machine exists
        install_real_binary("wget", binproviders="env,apt,brew")
        resolve_abxpkg_binary_env(hermetic_lib_dir, "wget")
        wget_path = hermetic_lib_dir / "env" / "bin" / "wget"
        assert wget_path.is_symlink()
        record = {
            "config": {
                "WGET_BINARY": str(wget_path),
                "CHROMIUM_VERSION": "123.4.5",
                "YTDLP_BINARY": "/tmp/archivebox-test-missing-yt-dlp",
            },
        }

        result = Machine.from_json(record)

        assert result is not None
        assert result.config is not None
        assert result.config.get("WGET_BINARY") == str(wget_path)
        assert result.config.get("CHROMIUM_VERSION") == "123.4.5"
        assert "YTDLP_BINARY" not in result.config

    def test_machine_from_jsonl_invalid(self):
        """Machine.from_json() should return None for invalid records."""
        result = Machine.from_json({"invalid": "record"})
        assert result is None

    def test_machine_current_drops_invalid_binary_paths_keeps_mirror(self, hermetic_lib_dir):
        """Machine.current() mirrors ArchiveBox.conf, only drops invalid binaries.

        ``Machine.config`` is the file ↔ DB mirror of ``ArchiveBox.conf``, so
        non-binary keys (``CHROME_ISOLATION``, ``CHROMIUM_VERSION``, etc.) are
        preserved on read. Only ``_BINARY`` paths get validated against
        the filesystem and dropped when stale/missing.
        """
        import archivebox.machine.models as models

        install_real_binary("node", binproviders="env,apt,brew")
        install_real_binary("wget", binproviders="env,apt,brew")
        resolve_abxpkg_binary_env(hermetic_lib_dir, "node", "wget")
        chrome_path = hermetic_lib_dir / "env" / "bin" / "node"
        node_path = hermetic_lib_dir / "env" / "bin" / "wget"
        external_path = Path(sys.executable)
        machine = Machine.current()
        machine.config = {
            "CHROME_BINARY": str(chrome_path),
            "NODE_BINARY": str(node_path),
            "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
            "CHROME_ISOLATION": "snapshot",
            "CHROME_USER_DATA_DIR": "/tmp/profile",
            "CHROMIUM_VERSION": "123.4.5",
            "YTDLP_BINARY": str(external_path),
            "WGET_BINARY": "/tmp/archivebox-test-missing-wget",
        }
        machine.save(update_fields=["config"])
        models.Machine._current = None

        refreshed = Machine.current()

        # Valid binary paths inside ABXPKG_LIB_DIR survive.
        assert refreshed.config is not None
        assert refreshed.config.get("CHROME_BINARY") == str(chrome_path)
        assert refreshed.config.get("NODE_BINARY") == str(node_path)
        # Non-binary mirror keys survive — they belong to ArchiveBox.conf.
        assert refreshed.config.get("ABX_INSTALL_CACHE") == {"wget": "2026-03-24T00:00:00+00:00"}
        assert refreshed.config.get("CHROME_ISOLATION") == "snapshot"
        assert refreshed.config.get("CHROME_USER_DATA_DIR") == "/tmp/profile"
        assert refreshed.config.get("CHROMIUM_VERSION") == "123.4.5"
        # Existing external paths remain valid overrides; missing paths are stale.
        assert refreshed.config["YTDLP_BINARY"] == str(external_path)
        assert refreshed.config is not None
        assert "WGET_BINARY" not in refreshed.config

    def test_get_config_auto_applies_current_machine_config(self, hermetic_lib_dir):
        """get_config() applies the full Machine.config mirror as scope overrides.

        ``Machine.config`` mirrors ``ArchiveBox.conf``, so non-binary user keys
        like ``CHROME_ISOLATION`` flow through into the merged ``get_config()``
        result alongside validated binary paths.
        """
        import archivebox.machine.models as models
        from archivebox.config.common import get_config

        lib_dir = get_config(include_machine=False).ABXPKG_LIB_DIR
        assert lib_dir == hermetic_lib_dir
        install_real_binary("node", binproviders="env,apt,brew")
        resolve_abxpkg_binary_env(lib_dir, "node")
        chrome_path = lib_dir / "env" / "bin" / "node"
        machine = Machine.current()
        machine.config = {
            "CHROME_BINARY": str(chrome_path),
            "ABX_INSTALL_CACHE": {"chrome": "2026-03-24T00:00:00+00:00"},
            "CHROME_ISOLATION": "snapshot",
        }
        machine.save(update_fields=["config"])
        models.Machine._current = machine

        config = get_config()

        assert config["CHROME_BINARY"] == str(chrome_path)
        assert config["CHROME_ISOLATION"] == "snapshot"

    def test_machine_manager_current(self):
        """Machine.objects.current() should return current machine."""
        machine = Machine.current()
        assert machine is not None
        assert machine.id == Machine.current().id


class TestNetworkInterfaceModel:
    """Test the NetworkInterface model."""

    def test_networkinterface_current_creates_interface(self):
        """NetworkInterface.current() should create an interface if none exists."""
        interface = NetworkInterface.current()

        assert interface is not None
        assert interface.id is not None
        assert interface.machine is not None
        assert interface.ip_local is not None
        assert (interface.isp, interface.city, interface.region, interface.country) == ("", "", "", "")

    def test_networkinterface_current_returns_cached(self):
        """NetworkInterface.current() should return cached interface within recheck interval."""
        interface1 = NetworkInterface.current()
        interface2 = NetworkInterface.current()

        assert interface1.id == interface2.id

    def test_networkinterface_refresh_renews_unchanged_interface(self):
        interface = NetworkInterface.current(refresh=True)
        NetworkInterface.objects.filter(pk=interface.pk).update(modified_at=timezone.now() - timedelta(days=1))
        interface.refresh_from_db()
        before = timezone.now()
        refreshed = NetworkInterface.current(refresh=True)
        refreshed.refresh_from_db()
        assert refreshed.modified_at >= before
        assert NetworkInterface.current(refresh=True) is refreshed

    def test_networkinterface_manager_current(self):
        """NetworkInterface.objects.current() should return current interface."""
        interface = NetworkInterface.current()
        assert interface is not None

    def test_networkinterface_optional_location_fields_default_to_blank(self, machine):
        interface = NetworkInterface.objects.create(
            machine=machine,
            mac_address="00:00:00:00:00:01",
            ip_public="127.0.0.1",
            ip_local="127.0.0.1",
            dns_server="127.0.0.1",
        )

        assert interface.hostname == ""
        assert interface.iface == ""
        assert interface.isp == ""
        assert interface.city == ""
        assert interface.region == ""
        assert interface.country == ""

    def test_networkinterface_identity_ignores_randomized_mac_address(self, machine):
        NetworkInterface.objects.create(
            machine=machine,
            mac_address="00:00:00:00:00:01",
            ip_public="127.0.0.1",
            ip_local="127.0.0.1",
            dns_server="127.0.0.1",
        )

        with pytest.raises(IntegrityError), transaction.atomic():
            NetworkInterface.objects.create(
                machine=machine,
                mac_address="00:00:00:00:00:02",
                ip_public="127.0.0.1",
                ip_local="127.0.0.1",
                dns_server="127.0.0.1",
            )


@pytest.mark.django_db(transaction=True)
class TestBinaryModel:
    """Test the Binary model."""

    @pytest.fixture(autouse=True)
    def setup_machine(self, machine):
        self.machine = machine

    def test_binary_creation(self):
        """A resolved Binary should persist its detected installation."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine)

        assert binary.id is not None
        assert binary.name == "python"
        assert binary.status == Binary.StatusChoices.INSTALLED
        assert binary.is_valid

    def test_binary_is_valid(self):
        """Binary.is_valid should be True for installed binaries with a resolved path."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine)

        assert binary.is_valid

    def test_binary_manager_get_valid_binary(self):
        """BinaryManager.get_valid_binary() should find valid binaries."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine)

        result = Binary.objects.get_valid_binary("python")

        assert result is not None
        assert result.id == binary.id
        assert Path(result.abspath).resolve() == Path(sys.executable).resolve()

    def test_binary_update_and_requeue(self):
        """Binary.update_and_requeue() should update fields and save."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine)
        old_modified = binary.modified_at

        binary.update_and_requeue(
            status=Binary.StatusChoices.QUEUED,
            retry_at=timezone.now() + timedelta(seconds=60),
        )

        binary.refresh_from_db()
        assert binary.status == Binary.StatusChoices.QUEUED
        assert binary.modified_at > old_modified

    def test_binary_from_json_preserves_provider_overrides(self):
        """Binary.from_json() should persist provider overrides unchanged."""
        overrides = {
            "apt": {"install_args": ["chromium"]},
            "pnpm": {"install_args": "puppeteer"},
            "custom": {"install": "bash -lc 'echo ok'"},
        }

        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine, overrides=overrides)

        assert binary is not None
        assert binary.overrides == overrides

    def test_binary_from_json_preserves_provider_package_metadata(self):
        """A real Binary install should preserve provider-specific package metadata."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary(
            "python",
            machine=self.machine,
            overrides={"pip": {"install_args": ["python"]}},
        )

        assert binary is not None
        assert binary.overrides == {
            "pip": {
                "install_args": ["python"],
            },
        }

    @pytest.mark.django_db(transaction=True)
    def test_binary_lib_bin_symlink_waits_for_outer_transaction_commit(self, tmp_path):
        """Binary DB projection writes can be direct, but convenience symlinks must run after commit."""
        from archivebox.tests.conftest import install_real_binary

        binary = install_real_binary("python", machine=self.machine)
        source = Path(binary.abspath)
        lib_bin_dir = tmp_path / "lib" / "bin"
        symlink = lib_bin_dir / "python"

        with transaction.atomic():
            binary.symlink_to_lib_bin_after_commit(lib_bin_dir)
            assert not symlink.exists()

        assert symlink.is_symlink()
        assert symlink.resolve() == source.resolve()


class TestBinaryLifecycle:
    """Test Binary lifecycle prerequisites."""

    @pytest.fixture(autouse=True)
    def setup_binary(self, binary):
        self.binary = binary

    def test_binary_can_install_checks_name_and_binproviders(self):
        assert self.binary.can_install

        self.binary.binproviders = ""
        self.binary.save()
        assert not self.binary.can_install


class TestProcessModel:
    """Test the Process model."""

    @pytest.fixture(autouse=True)
    def setup_machine(self, machine, binary, tmp_path):
        self.machine = machine
        self.binary = binary
        self.pwd = str(tmp_path)

    def test_process_binary_uses_one_lookup_for_all_references(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        # Resolve a configured binary name before the launcher's exact path.
        shell = Binary.objects.create(machine=self.machine, name="sh", abspath="/bin/sh")
        script = str(Path(__file__).parents[1] / "cli" / "archivebox_manage.py")
        for configured, command, expected in (
            (self.binary.name, shell.abspath, self.binary),
            (script, self.binary.abspath, self.binary),
            ("", script, None),
        ):
            process = Process(machine=self.machine, cmd=[command], env={"PYTHON_BINARY": configured})
            with CaptureQueriesContext(connection) as queries:
                prior, subscribed = process.prepare_hook_start(plugin_name="python", hook_path=script)
            assert prior is None and not subscribed
            assert process.binary == expected
            assert process.binary_id == (expected.pk if expected else None)
            lookups = [q for q in queries if 'FROM "machine_binary"' in q["sql"]]
            assert len(lookups) == 1
            assert len(queries) == 1
            assert 'FROM "machine_process"' in lookups[0]["sql"]

        process.pid = os.getpid()
        process.started_at = timezone.now()
        process.save()
        prior, _ = process.prepare_hook_start(plugin_name="python", hook_path=script)
        assert prior == process.pk
        process.started_at = require(process.started_at) + timedelta(seconds=1)
        prior, _ = process.prepare_hook_start(plugin_name="python", hook_path=script)
        assert prior is None

    def test_process_creation(self):
        """Process should be created with default values."""
        process = Process.objects.create(
            machine=self.machine,
            binary=self.binary,
            cmd=[self.binary.abspath, "--version"],
            pwd=self.pwd,
        )

        assert process.id is not None
        assert process.cmd == [self.binary.abspath, "--version"]
        assert process.status == Process.StatusChoices.QUEUED
        assert process.pid is None
        assert process.exit_code is None

    def test_process_to_jsonl(self):
        """Process.to_json() should serialize correctly."""
        process = Process.objects.create(
            machine=self.machine,
            binary=self.binary,
            cmd=[self.binary.abspath, "--version"],
            pwd=self.pwd,
            timeout=60,
        )
        json_data = process.to_json()

        assert json_data["type"] == "Process"
        assert json_data["cmd"] == [self.binary.abspath, "--version"]
        assert json_data["pwd"] == self.pwd
        assert json_data["timeout"] == 60

    def test_process_update_and_requeue(self):
        """Process.update_and_requeue() should update fields and save."""
        process = Process.objects.create(
            machine=self.machine,
            binary=self.binary,
            cmd=[self.binary.abspath, "--version"],
            pwd=self.pwd,
        )

        process.update_and_requeue(
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=_current_process_started_at(),
        )

        process.refresh_from_db()
        assert process.status == Process.StatusChoices.RUNNING
        assert process.pid == os.getpid()
        assert process.started_at is not None


class TestProcessCurrent:
    """Test Process.current() method."""

    @pytest.mark.parametrize("discover_interface", [False, True])
    def test_process_registration_uses_only_known_network_interfaces(self, initialized_archive, discover_interface):
        from archivebox.tests.conftest import run_python_cwd

        stdout, stderr, code = run_python_cwd(
            f"""
import django
django.setup()
from archivebox.machine.models import Machine, NetworkInterface, Process
machine = Machine.current()
NetworkInterface.objects.filter(machine=machine).delete()
interface = NetworkInterface.current() if {discover_interface!r} else None
process = Process.current()
assert process.machine_id == machine.pk
assert process.iface_id == (interface.pk if interface else None)
assert NetworkInterface.objects.filter(machine=machine).count() == int({discover_interface!r})
process.refresh_from_db()
assert process.iface_id == (interface.pk if interface else None)
print("process registration passed")
""",
            cwd=initialized_archive,
        )
        assert code == 0, stderr
        assert "process registration passed" in stdout

    def test_process_current_creates_record(self):
        """Process.current() should create a Process for current PID."""
        interface = NetworkInterface.current()
        proc = Process.current()

        assert proc is not None
        assert proc.pid == os.getpid()
        assert proc.status == Process.StatusChoices.RUNNING
        assert proc.machine is not None
        assert proc.iface is not None
        assert proc.iface.machine_id == proc.machine_id
        assert proc.iface_id == interface.pk
        assert proc.started_at is not None
        assert proc.env[PROCESS_PID_NAMESPACE_KEY] == get_current_pid_namespace()

    def test_process_current_caches(self):
        """Process.current() should cache the result."""
        proc1 = Process.current()
        proc2 = Process.current()

        assert proc1.id == proc2.id

    def test_process_detect_type_runner(self):
        """_detect_process_type should detect the background runner command."""
        old_argv = sys.argv
        try:
            sys.argv = ["archivebox", "run", "--daemon"]
            result = Process._detect_process_type()
            assert result == Process.TypeChoices.ORCHESTRATOR
        finally:
            sys.argv = old_argv

    def test_process_detect_type_runner_watch(self):
        """runner_watch should be classified as a worker, not the orchestrator itself."""
        old_argv = sys.argv
        try:
            sys.argv = ["archivebox", "manage", "runner_watch", "--bind-url=http://127.0.0.1:5797"]
            result = Process._detect_process_type()
            assert result == Process.TypeChoices.WORKER
        finally:
            sys.argv = old_argv

    def test_process_detect_type_cli(self):
        """_detect_process_type should detect CLI commands."""
        old_argv = sys.argv
        try:
            sys.argv = ["archivebox", "add", "http://example.com"]
            result = Process._detect_process_type()
            assert result == Process.TypeChoices.ADD
        finally:
            sys.argv = old_argv

    def test_process_detect_type_binary(self):
        """_detect_process_type should detect non-ArchiveBox subprocesses as binary processes."""
        old_argv = sys.argv
        try:
            sys.argv = ["/usr/bin/wget", "https://example.com"]
            result = Process._detect_process_type()
            assert result == Process.TypeChoices.BINARY
        finally:
            sys.argv = old_argv

    def test_process_proc_allows_interpreter_wrapped_script(self, binary):
        """Process.proc should accept a script recorded in DB when wrapped by an interpreter in psutil."""
        import psutil

        script = Path(__file__).parents[1] / "cli" / "archivebox_manage.py"
        process = subprocess.Popen(
            [binary.abspath, str(script), "shell"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        try:
            os_proc = psutil.Process(process.pid)
            proc = Process.objects.create(
                machine=Machine.current(),
                cmd=[str(script), "shell"],
                pid=process.pid,
                status=Process.StatusChoices.RUNNING,
                started_at=datetime.fromtimestamp(os_proc.create_time(), tz=timezone.get_current_timezone()),
            )

            resolved_proc = proc.proc
            assert resolved_proc is not None
            assert resolved_proc.pid == process.pid
        finally:
            assert process.stdin is not None
            process.stdin.close()
            process.wait(timeout=30)


class TestProcessHierarchy:
    """Test Process parent/child relationships."""

    @pytest.fixture(autouse=True)
    def setup_machine(self, machine):
        self.machine = machine

    def test_process_parent_child(self, live_process_identity_factory):
        """Process should track parent/child relationships."""
        parent_pid, parent_started_at = live_process_identity_factory()
        child_pid, child_started_at = live_process_identity_factory()
        parent = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.CLI,
            status=Process.StatusChoices.RUNNING,
            pid=parent_pid,
            started_at=parent_started_at,
        )

        child = Process.objects.create(
            machine=self.machine,
            parent=parent,
            process_type=Process.TypeChoices.WORKER,
            status=Process.StatusChoices.RUNNING,
            pid=child_pid,
            started_at=child_started_at,
        )

        assert child.parent == parent
        assert child in parent.children.all()

    def test_process_root(self, live_process_identity_factory):
        """Process.root should return the root of the hierarchy."""
        root_pid, root_started_at = live_process_identity_factory()
        child_pid, child_started_at = live_process_identity_factory()
        grandchild_pid, grandchild_started_at = live_process_identity_factory()
        root = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.CLI,
            status=Process.StatusChoices.RUNNING,
            pid=root_pid,
            started_at=root_started_at,
        )
        child = Process.objects.create(
            machine=self.machine,
            parent=root,
            status=Process.StatusChoices.RUNNING,
            pid=child_pid,
            started_at=child_started_at,
        )
        grandchild = Process.objects.create(
            machine=self.machine,
            parent=child,
            status=Process.StatusChoices.RUNNING,
            pid=grandchild_pid,
            started_at=grandchild_started_at,
        )

        assert grandchild.root == root
        assert child.root == root
        assert root.root == root

    def test_process_depth(self, live_process_identity_factory):
        """Process.depth should return depth in tree."""
        root_pid, root_started_at = live_process_identity_factory()
        child_pid, child_started_at = live_process_identity_factory()
        root = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=root_pid,
            started_at=root_started_at,
        )
        child = Process.objects.create(
            machine=self.machine,
            parent=root,
            status=Process.StatusChoices.RUNNING,
            pid=child_pid,
            started_at=child_started_at,
        )

        assert root.depth == 0
        assert child.depth == 1


class TestProcessLifecycle:
    """Test Process lifecycle methods."""

    @pytest.fixture(autouse=True)
    def setup_machine(self, machine, binary):
        self.machine = machine
        self.binary = binary

    def test_process_is_running_current_pid(self):
        """is_running should be True for current PID."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=_current_process_started_at(),
        )

        with CaptureQueriesContext(connection) as queries:
            assert proc.is_running
        machine_reads = [row["sql"] for row in queries if 'FROM "machine_machine"' in row["sql"]]
        assert len(machine_reads) == 1, machine_reads
        assert machine_reads[0].split(" FROM ")[0] == 'SELECT "machine_machine"."id", "machine_machine"."guid"'
        # A stale row with this live PID must still fail start-time validation;
        # projecting Machine fields must not turn PID equality into ownership.
        proc.started_at -= timedelta(minutes=1)
        proc.save(update_fields=["started_at"])
        assert proc.proc is None

    def test_process_is_running_reaped_process(self):
        """is_running should be False after the recorded OS process exits."""
        pid, started_at = _reaped_process_identity(self.binary.abspath)
        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            started_at=started_at,
        )

        assert not proc.is_running

    def test_cross_namespace_process_is_not_resolved_or_signaled_by_local_pid(self):
        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=_current_process_started_at(),
            env={PROCESS_PID_NAMESPACE_KEY: f"{get_current_pid_namespace()}-other"},
        )

        assert not proc.shares_pid_namespace
        assert proc.proc is None
        assert proc.is_running
        assert proc.kill() is False
        assert proc.kill_tree() == 0

        proc.refresh_from_db()
        assert proc.status == Process.StatusChoices.RUNNING

    def test_kill_tree_stops_descendants_started_during_shutdown(self, tmp_path):
        import psutil

        from archivebox.tests.conftest import pid_is_alive

        late_child_file = tmp_path / "late-child"
        command = [
            sys.executable,
            "-c",
            dedent("""
                import signal
                import subprocess
                import sys
                from pathlib import Path

                import psutil

                def on_term(signum, frame):
                    child = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
                    started_at = psutil.Process(child.pid).create_time()
                    Path(sys.argv[1]).write_text(f"{child.pid} {started_at}")

                signal.signal(signal.SIGTERM, on_term)
                print("READY", flush=True)
                while True:
                    signal.pause()
            """),
            str(late_child_file),
        ]
        owner = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, start_new_session=True)
        sibling = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
        try:
            assert owner.stdout is not None and owner.stdout.readline() == "READY\n"
            live_owner = psutil.Process(owner.pid)
            assert live_owner.children() == []
            process = Process.objects.create(
                machine=self.machine,
                pid=owner.pid,
                cmd=command,
                process_type=Process.TypeChoices.ORCHESTRATOR,
                started_at=datetime.fromtimestamp(live_owner.create_time(), tz=timezone.get_current_timezone()),
                status=Process.StatusChoices.RUNNING,
            )
            process.kill_tree(graceful_timeout=1.0)
            assert owner.wait(timeout=2) == -signal.SIGKILL
            assert sibling.poll() is None
            pid = int(late_child_file.read_text().split()[0])
            deadline = time.monotonic() + 2
            while pid_is_alive(pid) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not pid_is_alive(pid), f"Late descendant {pid} still running"
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=2)
            try:
                if late_child_file.is_file():
                    pid, started_at = late_child_file.read_text().split()
                    late_child = psutil.Process(int(pid))
                    if late_child.create_time() == float(started_at):
                        late_child.kill()
            except psutil.NoSuchProcess:
                pass
            finally:
                sibling.kill()
                sibling.wait(timeout=2)

    def test_process_poll_detects_exit(self):
        """poll() should detect exited process."""
        pid, started_at = _reaped_process_identity(self.binary.abspath)
        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            started_at=started_at,
        )

        exit_code = proc.poll()

        assert exit_code is not None
        proc.refresh_from_db()
        assert proc.status == Process.StatusChoices.EXITED

    def test_process_poll_normalizes_negative_exit_code(self):
        """poll() should normalize -1 exit codes to 137."""
        pid, started_at = _reaped_process_identity(self.binary.abspath)
        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.EXITED,
            pid=pid,
            exit_code=-1,
            started_at=started_at,
        )

        exit_code = proc.poll()

        assert exit_code == 137
        proc.refresh_from_db()
        assert proc.exit_code == 137

    def test_process_terminate_dead_process(self):
        """terminate() should handle already-dead process."""
        pid, started_at = _reaped_process_identity(self.binary.abspath)
        proc = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            started_at=started_at,
        )

        result = proc.terminate()

        assert not result
        proc.refresh_from_db()
        assert proc.status == Process.StatusChoices.EXITED


class TestProcessClassMethods:
    """Test Process class methods for querying."""

    @pytest.fixture(autouse=True)
    def setup_machine(self, machine, binary):
        self.machine = machine
        self.binary = binary

    def test_get_running(self):
        """get_running should return running processes."""
        proc = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=_current_process_started_at(),
        )

        running = Process.get_running(process_type=Process.TypeChoices.HOOK)

        assert proc in running

    def test_get_running_count(self):
        """get_running_count should count running processes."""
        for i in range(3):
            Process.objects.create(
                machine=self.machine,
                process_type=Process.TypeChoices.HOOK,
                status=Process.StatusChoices.RUNNING,
                pid=os.getpid(),
                started_at=_current_process_started_at(),
            )

        count = Process.get_running_count(process_type=Process.TypeChoices.HOOK)
        assert count >= 3

    def test_cleanup_stale_running(self):
        """cleanup_stale_running should mark stale processes as exited."""
        pid, _started_at = _reaped_process_identity(self.binary.abspath)
        stale = Process.objects.create(
            machine=self.machine,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            started_at=timezone.now() - PID_REUSE_WINDOW - timedelta(hours=1),
        )

        cleaned = Process.cleanup_stale_running()

        assert cleaned >= 1
        stale.refresh_from_db()
        assert stale.status == Process.StatusChoices.EXITED

    def test_cleanup_stale_running_marks_timed_out_rows_exited(self):
        """cleanup_stale_running should retire RUNNING rows that exceed timeout + grace."""
        pid, _started_at = _reaped_process_identity(self.binary.abspath)
        stale = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            timeout=5,
            started_at=timezone.now() - PROCESS_TIMEOUT_GRACE - timedelta(seconds=10),
        )

        cleaned = Process.cleanup_stale_running()

        assert cleaned >= 1
        stale.refresh_from_db()
        assert stale.status == Process.StatusChoices.EXITED

    def test_cleanup_stale_running_marks_timed_out_live_hooks_exited(self):
        """Timed-out live hook rows should be retired in the DB without trying to kill the process."""
        stale = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            timeout=5,
            started_at=timezone.now() - PROCESS_TIMEOUT_GRACE - timedelta(seconds=10),
        )

        cleaned = Process.cleanup_stale_running()

        assert cleaned >= 1
        stale.refresh_from_db()
        assert stale.status == Process.StatusChoices.EXITED

    def test_cleanup_orphaned_workers_marks_dead_root_children_exited(self):
        """cleanup_orphaned_workers should retire rows whose CLI/orchestrator root is gone."""
        parent_pid, parent_started_at = _reaped_process_identity(self.binary.abspath)
        parent = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.CLI,
            status=Process.StatusChoices.RUNNING,
            pid=parent_pid,
            started_at=parent_started_at,
        )
        child = Process.objects.create(
            machine=self.machine,
            parent=parent,
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=os.getpid(),
            started_at=_current_process_started_at(),
        )

        cleaned = Process.cleanup_orphaned_workers()

        assert cleaned == 1
        child.refresh_from_db()
        assert child.status == Process.StatusChoices.EXITED

    def test_cleanup_orphaned_workers_marks_non_running_children_exited(self):
        """cleanup_orphaned_workers should retire child rows whose OS process is already gone."""
        pid, started_at = _reaped_process_identity(self.binary.abspath)
        child = Process.objects.create(
            machine=self.machine,
            process_type=Process.TypeChoices.HOOK,
            status=Process.StatusChoices.RUNNING,
            pid=pid,
            started_at=started_at,
        )

        cleaned = Process.cleanup_orphaned_workers()

        assert cleaned == 1
        child.refresh_from_db()
        assert child.status == Process.StatusChoices.EXITED
        assert child.ended_at is not None
        assert child.exit_code == 143


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.parametrize("cleanup", ["cleanup_stale_running", "cleanup_orphaned_workers"])
def test_process_cleanup_releases_reads_before_process_checks(cleanup, tmp_path):
    """Another real connection can write while recovery inspects live processes."""
    import sqlite3
    from django.db import connection

    from archivebox.tests.conftest import init_archive
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    init_archive(tmp_path)
    # The shared pytest worker can predate the hook timeout by the time this
    # test runs. These rows model hooks that are still inside their deadline.
    child, started_at = _spawn_blocked_process(sys.executable)
    with child, use_archivebox_db(tmp_path):
        machine = Machine.current()
        processes = [
            Process(
                machine=machine,
                process_type=Process.TypeChoices.HOOK,
                status=Process.StatusChoices.RUNNING,
                pid=child.pid,
                started_at=started_at,
            )
            for _ in range(105)
        ]
        Process.objects.bulk_create(processes)
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA journal_mode=DELETE")
        blocked = []
        checks = []
        writer = sqlite3.connect(connection.settings_dict["NAME"], timeout=0.01, uri=True)

        def observe(frame, event, arg):
            if (
                event == "call"
                and frame.f_code.co_name == ("poll" if cleanup == "cleanup_stale_running" else "is_running")
                and isinstance(frame.f_locals.get("self"), Process)
            ):
                checks.append(1)
                try:
                    writer.execute("UPDATE machine_machine SET hostname=hostname WHERE id=?", [machine.pk.hex])
                    writer.commit()
                except sqlite3.OperationalError as error:
                    writer.rollback()
                    blocked.append(str(error))

        previous = sys.getprofile()
        sys.setprofile(observe)
        try:
            getattr(Process, cleanup)()
        finally:
            sys.setprofile(previous)
            writer.close()
        assert len(checks) >= len(processes)
        assert blocked == []
        assert Process.objects.filter(pk__in=[p.pk for p in processes], status=Process.StatusChoices.RUNNING).count() == len(processes)
        assert child.poll() is None
        child.communicate(input="\n", timeout=5)
        assert child.returncode == 0


def test_binary_config_sanitizer_preserves_existing_external_paths(tmp_path):
    from django_machine_process.models import sanitize_machine_config

    active_lib = tmp_path / "active-lib"
    old_lib = tmp_path / "old-lib"
    old_lib.mkdir()
    external = Path(sys.executable)
    managed = old_lib / "python"
    managed.symlink_to(external)
    broken = old_lib / "missing-python"
    broken.symlink_to(old_lib / "missing-target")
    regular = tmp_path / "not-executable"
    regular.write_text("configuration is not binary execution validation")
    relative = os.path.relpath(external, Path.cwd())
    config = {
        "PYTHON_BINARY": str(external),
        "OLD_BINARY": str(managed),
        "RELATIVE_BINARY": relative,
        "NAME_BINARY": "python3",
        "REGULAR_BINARY": str(regular),
        "MISSING_BINARY": str(old_lib / "absent"),
        "BROKEN_BINARY": str(broken),
        "EMPTY_BINARY": " ",
        "TIMEOUT": 42,
    }
    result = sanitize_machine_config(config, lib_dir=active_lib)
    assert result == {key: value for key, value in config.items() if key not in {"MISSING_BINARY", "BROKEN_BINARY", "EMPTY_BINARY"}}
    # A real uninstall/move still clears a now-missing managed symlink.
    managed.unlink()
    assert "OLD_BINARY" not in sanitize_machine_config(config, lib_dir=active_lib)
