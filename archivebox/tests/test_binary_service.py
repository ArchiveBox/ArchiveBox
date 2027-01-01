import sys
import uuid
import asyncio
import shutil
from pathlib import Path

import pytest
from django.utils import timezone

from archivebox.machine.models import Binary, Machine, Process
from archivebox.tests.conftest import run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


def _runtime_env(data_dir: Path, *, lib_dir: Path | None = None, **extra: str) -> dict[str, str]:
    lib_dir = lib_dir or data_dir / "lib"
    return {
        "ABXPKG_LIB_DIR": str(lib_dir),
        **extra,
    }


def _run_real_binary_lifecycle(data_dir: Path, *, name: str, binproviders: str, env: dict[str, str]):
    """Run a real Binary model through its abxpkg-backed lifecycle."""
    script = (
        "from archivebox.machine.models import Binary, Machine; "
        f"binary = Binary.objects.create(machine=Machine.current(), name={name!r}, binproviders={binproviders!r}, status=Binary.StatusChoices.QUEUED); "
        "assert binary.install_claimed(lock_seconds=600); "
        "print('BINARY_LIFECYCLE_E2E_DONE')"
    )
    return run_archivebox_cmd(
        ["shell", "-c", script],
        cwd=data_dir,
        timeout=120,
        env=env,
        default_cli_env=True,
        disable_extractors=True,
    )


def test_binary_request_preserves_native_overrides_in_db():
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService
    from abx_dl.orchestrator import create_bus
    from archivebox.services.binary_service import ArchiveBoxBinaryService

    machine = Machine.current()
    overrides = {
        "pip": {
            "install_args": ["imagesize>=2.0.0"],
        },
    }
    binary = Binary.objects.create(
        machine=machine,
        name="python3",
        binproviders="env,pip",
        overrides=overrides,
        status=Binary.StatusChoices.QUEUED,
        retry_at=timezone.now(),
    )
    assert binary.install_claimed(lock_seconds=600)
    binary.refresh_from_db()
    assert binary.status == Binary.StatusChoices.INSTALLED
    assert Path(binary.abspath).resolve() == Path(sys.executable).resolve()
    bus = create_bus(name=f"test_binary_native_overrides_{uuid.uuid4().hex[:8]}")
    ArchiveBoxBinaryService(bus)
    BinaryService(bus)
    binary_events: list[BinaryEvent] = []

    async def on_BinaryEvent(event: BinaryEvent) -> None:
        binary_events.append(event)

    bus.on(BinaryEvent, on_BinaryEvent)

    async def run_event() -> None:
        await bus.emit(
            BinaryRequestEvent(
                name="python3",
                binproviders="env,pip",
                overrides=overrides,
            ),
        ).now()
        await bus.wait_until_idle()

    asyncio.run(run_event())

    binary.refresh_from_db()
    assert binary.status == Binary.StatusChoices.INSTALLED
    assert binary.overrides == overrides
    assert binary_events
    assert binary_events[-1].overrides == overrides


def test_binary_request_installs_env_binary_and_recovers_stale_cache(initialized_archive, tmp_path):
    name = "archivebox"
    provider_bin_dir = initialized_archive / "lib" / "env" / "bin"
    host_binary = shutil.which(name)
    assert host_binary is not None
    runtime_env = _runtime_env(initialized_archive)
    _cmd_result = _run_real_binary_lifecycle(initialized_archive, name=name, binproviders="env", env=runtime_env)
    stdout, stderr, returncode = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

    assert returncode == 0, stderr
    assert "BINARY_LIFECYCLE_E2E_DONE" in stdout

    with use_archivebox_db(initialized_archive):
        binary = Binary.objects.get(name=name)
        machine_id = str(binary.machine_id)
        first_binary_id = str(binary.id)
        first_abspath = Path(binary.abspath)
        binary_processes = list(Process.objects.filter(process_type=Process.TypeChoices.BINARY).order_by("created_at"))

    assert binary.status == Binary.StatusChoices.INSTALLED
    assert binary.version
    assert binary.binprovider == "env"
    assert binary.binproviders == "env"
    assert first_abspath.exists()
    # CI links .venv to the worker's uv environment. Normalize the directory
    # but keep the launcher name so a managed env/bin alias cannot pass.
    assert first_abspath == Path(host_binary).parent.resolve() / name
    assert first_abspath.samefile(host_binary)
    assert (provider_bin_dir / name).resolve() == first_abspath.resolve()
    assert (provider_bin_dir / name).is_symlink()
    assert (initialized_archive / "lib" / "env" / "bin" / name).exists()
    assert (initialized_archive / "machines" / machine_id / "binaries" / name / "index.jsonl").exists()
    assert binary_processes
    assert binary_processes[-1].status == Process.StatusChoices.EXITED
    assert binary_processes[-1].exit_code == 0
    assert binary_processes[-1].ended_at is not None
    assert binary_processes[-1].started_at < binary_processes[-1].ended_at
    assert any(f"--name={name}" in arg for arg in binary_processes[-1].cmd)

    _cmd_result = run_archivebox_cmd(
        ["version"],
        cwd=initialized_archive,
        timeout=60,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    version_stdout, version_stderr, version_code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
    assert version_code == 0, version_stderr
    assert name in version_stdout
    assert binary.version in version_stdout

    # Remove only the managed alias, never the host installation now stored
    # in Binary.abspath. Re-resolution must restore the alias and reuse the row.
    (provider_bin_dir / name).unlink()

    _cmd_result = run_archivebox_cmd(
        ["run", f"--binary-id={first_binary_id}"],
        cwd=initialized_archive,
        timeout=120,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    rerun_stdout, rerun_stderr, rerun_code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

    assert rerun_code == 0, rerun_stdout + rerun_stderr
    with use_archivebox_db(initialized_archive):
        recovered = Binary.objects.get(pk=first_binary_id)
        process_count = Process.objects.filter(process_type=Process.TypeChoices.BINARY).count()

    assert recovered.status == Binary.StatusChoices.INSTALLED
    assert recovered.version == binary.version
    assert Path(recovered.abspath).exists()
    assert Path(recovered.abspath).resolve() == Path(host_binary).resolve()
    assert process_count >= 2

    changed_lib_dir = tmp_path / "changed-lib"
    changed_provider_bin_dir = changed_lib_dir / "env" / "bin"
    changed_runtime_env = _runtime_env(
        initialized_archive,
        lib_dir=changed_lib_dir,
    )

    with use_archivebox_db(initialized_archive):
        Binary.objects.get(pk=first_binary_id).update_and_requeue(
            status=Binary.StatusChoices.QUEUED,
            retry_at=None,
        )

    _cmd_result = run_archivebox_cmd(
        ["run", f"--binary-id={first_binary_id}"],
        cwd=initialized_archive,
        timeout=120,
        env=changed_runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    relib_stdout, relib_stderr, relib_code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

    assert relib_code == 0, relib_stdout + relib_stderr
    with use_archivebox_db(initialized_archive):
        relibbed = Binary.objects.get(pk=first_binary_id)

    assert relibbed.status == Binary.StatusChoices.INSTALLED
    assert relibbed.version == binary.version
    assert Path(relibbed.abspath) == first_abspath
    assert (changed_provider_bin_dir / name).is_symlink()
    assert (changed_provider_bin_dir / name).resolve() == first_abspath.resolve()
    assert Path(relibbed.abspath).exists()
    assert Path(relibbed.abspath).resolve() == Path(host_binary).resolve()


def test_failed_crawl_dependency_is_not_an_install_job(initialized_archive, recursive_test_site, hermetic_lib_dir):
    from archivebox.tests.conftest import cli_env

    missing = initialized_archive / "bin" / "wget"
    env = cli_env(wget=True, WGET_BINARY=str(missing), ABXPKG_LIB_DIR=str(hermetic_lib_dir))
    result = run_archivebox_cmd(["add", "--plugins=wget", recursive_test_site["root_url"]], cwd=initialized_archive, env=env)
    assert result.returncode == 0, result.stderr
    with use_archivebox_db(initialized_archive):
        binary = Binary.objects.get(name=missing.name)
        process = Process.objects.get(binary=binary, process_type=Process.TypeChoices.BINARY)
        assert process.exit_code == 1
        assert str(missing) in process.stderr
        assert binary.retry_at is None

    # A later worker would retry the basename without the original path constraint.
    result = run_archivebox_cmd(["run"], cwd=initialized_archive, env=env)
    assert result.returncode == 0, result.stderr
    with use_archivebox_db(initialized_archive):
        assert Process.objects.filter(binary=binary, process_type=Process.TypeChoices.BINARY).count() == 1
        assert not Binary.objects.get(pk=binary.pk).abspath
    assert not missing.exists()


def test_missing_binary_request_stays_queued_then_recovers_when_provider_can_resolve(initialized_archive):
    name = "httpie"
    provider_bin_dir = initialized_archive / "lib" / "pip" / "venv" / "bin"
    runtime_env = _runtime_env(initialized_archive)

    failed = run_archivebox_cmd(
        ["install", "--binproviders=env", name],
        cwd=initialized_archive,
        timeout=120,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert f"Binary {name} installation failed" in failed.stderr

    with use_archivebox_db(initialized_archive):
        queued = Binary.objects.get(name=name)
        queued_id = str(queued.id)
        failed_process = Process.objects.filter(binary_id=queued_id).latest("created_at")
        machine_config = Machine.objects.get(pk=queued.machine_id).config or {}

    assert queued.status == Binary.StatusChoices.QUEUED
    assert queued.abspath == ""
    assert queued.retry_at is not None
    assert failed_process.status == Process.StatusChoices.EXITED
    assert failed_process.exit_code == 1
    assert f"{name.upper().replace('-', '_')}_BINARY" not in machine_config
    assert not (provider_bin_dir / name).exists()

    recovered_install = run_archivebox_cmd(
        ["install", "--binproviders=pip", name],
        cwd=initialized_archive,
        timeout=120,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    assert recovered_install.returncode == 0, recovered_install.stdout + recovered_install.stderr
    repeated_install = run_archivebox_cmd(
        ["install", "--binproviders=pip", name],
        cwd=initialized_archive,
        timeout=120,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    assert repeated_install.returncode == 0, repeated_install.stdout + repeated_install.stderr
    # Changing the provider policy runs a real installation request against the
    # now-warm cache. Its fast result must still finalize the DB projection.
    cached_install = run_archivebox_cmd(
        ["install", "--binproviders=pip,env", name],
        cwd=initialized_archive,
        timeout=120,
        env=runtime_env,
        default_cli_env=True,
        disable_extractors=True,
    )
    assert cached_install.returncode == 0, cached_install.stdout + cached_install.stderr
    with use_archivebox_db(initialized_archive):
        recovered = Binary.objects.get(pk=queued_id)
        # Providers may resolve their own dependencies during installation. Those
        # Process rows are not attempts to install this binary; track its exact
        # identity instead of assuming the last two global rows belong to it.
        process_exit_codes = list(
            Process.objects.filter(binary_id=queued_id).order_by("created_at").values_list("exit_code", flat=True),
        )

    assert recovered.status == Binary.StatusChoices.INSTALLED
    assert recovered.version
    assert Path(recovered.abspath).exists()
    assert Path(recovered.abspath) == provider_bin_dir / name
    assert recovered.binprovider == "pip"
    assert Path(recovered.abspath).is_file()
    assert process_exit_codes == [1, 0, 0]


def test_queued_binary_resolution_coalesces_identical_installation(initialized_archive):
    runtime_env = _runtime_env(initialized_archive)
    # Cold and warm resolutions may report an env/bin projection or its
    # launcher. They must describe one installation in the database.
    for _ in range(2):
        first = _run_real_binary_lifecycle(initialized_archive, name="archivebox", binproviders="env", env=runtime_env)
        assert first.returncode == 0, first.stdout + first.stderr
    with use_archivebox_db(initialized_archive):
        assert Binary.objects.filter(name="archivebox").count() == 1
        original = Binary.objects.get(name="archivebox")
        identity = (original.abspath, original.version, original.sha256)
        successes = original.num_uses_succeeded
        other_identities = {
            str(row.id): (row.abspath, row.version, row.sha256) for row in Binary.objects.filter(name="archivebox").exclude(pk=original.pk)
        }
        original_process_ids = list(original.process_set.values_list("id", flat=True))
        assert original_process_ids

    # A queued request can resolve to an installation already projected from
    # another request or a hook's cache. Exercise the real warm-cache path.
    second = _run_real_binary_lifecycle(initialized_archive, name="archivebox", binproviders="env", env=runtime_env)
    assert second.returncode == 0, second.stdout + second.stderr
    with use_archivebox_db(initialized_archive):
        resolved = Binary.objects.get(name="archivebox", abspath=identity[0], version=identity[1], sha256=identity[2])
        assert (resolved.abspath, resolved.version, resolved.sha256) == identity
        assert resolved.status == Binary.StatusChoices.INSTALLED
        assert resolved.retry_at is None
        assert resolved.num_uses_succeeded == successes + 1
        assert Process.objects.filter(id__in=original_process_ids, binary=resolved, exit_code=0).count() == len(original_process_ids)
        processes = list(resolved.process_set.order_by("created_at"))
        assert len(processes) == len(original_process_ids) + 1
        assert all(process.status == Process.StatusChoices.EXITED and process.exit_code == 0 and process.ended_at for process in processes)
        for binary_id, other_identity in other_identities.items():
            other = Binary.objects.get(pk=binary_id)
            assert (other.abspath, other.version, other.sha256) == other_identity
        assert Binary.objects.filter(name="archivebox").count() == len(other_identities) + 1


def test_missing_binary_lookup_does_not_queue_an_install(initialized_archive, hermetic_lib_dir):
    # Use the same public resolver as "archivebox version" with the collection's
    # binary services so a lookup also exercises DB projection and shutdown.
    script = """
import asyncio
from abx_dl.dependencies import resolve_binary_requests
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.services.binary_service import binary_config, binary_services

async def lookup():
    config, _ = await binary_config()
    async with binary_services("ArchiveBoxVersionBinaryCheck", 60, config, get_plugin_catalog()) as (bus, _):
        specs = {"python3": {"name": "python3", "binproviders": "env", "max_version": "2.7.18"}}
        print(await resolve_binary_requests(bus, specs))

asyncio.run(lookup())
"""
    result = run_archivebox_cmd(
        ["shell", "-c", script],
        cwd=initialized_archive,
        env=_runtime_env(initialized_archive, lib_dir=hermetic_lib_dir),
    )
    assert result.returncode == 0, result.stderr
    assert "{'python3': None}" in result.stdout.splitlines()
    with use_archivebox_db(initialized_archive):
        assert not Binary.objects.filter(name="python3").exists()
        assert not Process.objects.filter(process_type=Process.TypeChoices.BINARY).exists()


def test_missing_binary_lookup_during_crawl(initialized_archive, recursive_test_site, hermetic_lib_dir):
    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import cli_env

    env = cli_env(wget=True, ABXPKG_LIB_DIR=str(hermetic_lib_dir))
    queued = run_archivebox_cmd(["add", "--bg", "--plugins=wget", recursive_test_site["root_url"]], cwd=initialized_archive, env=env)
    assert queued.returncode == 0, queued.stderr
    # A subscriber can probe an optional tool without opting in to installation.
    # The version limit must also miss on hosts with HTTPie installed.
    script = """
import asyncio
from abx_dl.events import CrawlStartEvent
from abxpkg.binary_service import BinaryRequestEvent
from archivebox.crawls.models import Crawl
from archivebox.workers.runner import CrawlRunner

async def lookup(event: CrawlStartEvent):
    request = await event.emit(BinaryRequestEvent(name="httpie", binproviders="env", max_version="0.0.1")).now()
    print(request.name, await request.event_results_list(raise_if_none=False))

runner = CrawlRunner(Crawl.objects.get(), show_progress=False)
runner.bus.on(CrawlStartEvent, lookup)
asyncio.run(runner.run())
"""
    result = run_archivebox_cmd(["shell", "-c", script], cwd=initialized_archive, env=env, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "httpie []" in result.stdout.splitlines()
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.filter(archiveresult__plugin="wget", archiveresult__status="succeeded").exists()
        assert not Binary.objects.filter(name="httpie").exists()
        assert not Process.objects.filter(process_type=Process.TypeChoices.BINARY, cmd__2="--name=httpie").exists()


def test_hook_cache_preserves_python_virtualenv_path(initialized_archive):
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService
    from abx_dl.orchestrator import create_bus
    from archivebox.services.binary_service import ArchiveBoxBinaryService, project_abxpkg_derived_cache_to_db

    assert sys.prefix != sys.base_prefix
    lib_dir = initialized_archive / "lib"
    with use_archivebox_db(initialized_archive):
        bus = create_bus(name=f"test_binary_venv_{uuid.uuid4().hex[:8]}")
        ArchiveBoxBinaryService(bus)
        BinaryService(bus)

        async def resolve():
            await bus.emit(BinaryRequestEvent(name=sys.executable, binproviders="env", lib_dir=lib_dir, auto_install=False)).now()
            await bus.wait_until_idle()

        asyncio.run(resolve())
        name = Path(sys.executable).name
        binary = Binary.objects.get(name=name)
        assert binary.abspath == sys.executable
        assert binary.status == Binary.StatusChoices.INSTALLED
        assert binary.retry_at is None
        process = Process.objects.get(binary=binary)
        assert process.cmd[:2] == ["abxpkg", "load"]
        assert process.exit_code == 0
        project_abxpkg_derived_cache_to_db(lib_dir)
        binary.refresh_from_db()
        assert Binary.objects.filter(name=name).count() == 1
        assert binary.abspath == sys.executable
        assert (Path(binary.abspath).parent.parent / "pyvenv.cfg").is_file()


def test_hook_cache_repairs_legacy_projection_duplicates(initialized_archive):
    from archivebox.services.binary_service import project_abxpkg_derived_cache_to_db

    result = _run_real_binary_lifecycle(initialized_archive, name="archivebox", binproviders="env", env=_runtime_env(initialized_archive))
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(initialized_archive):
        original = Binary.objects.get(name="archivebox")
        alias = initialized_archive / "lib" / "env" / "bin" / "archivebox"
        assert alias.is_symlink()
        assert alias.resolve() == Path(original.abspath).resolve()
        # Preserve the two real paths recorded by old releases, including
        # Process history linked to the alias rather than the launcher row.
        legacy = Binary.objects.create(
            machine=original.machine,
            name=original.name,
            abspath=str(alias),
            version=original.version,
            sha256=original.sha256,
            status=Binary.StatusChoices.INSTALLED,
            num_uses_succeeded=2,
            num_uses_failed=1,
        )
        process_ids = list(original.process_set.values_list("id", flat=True))
        assert process_ids
        Process.objects.filter(id__in=process_ids).update(binary=legacy)
        project_abxpkg_derived_cache_to_db(initialized_archive / "lib")
        repaired = Binary.objects.get(name="archivebox")
        assert repaired.abspath == original.abspath
        assert repaired.num_uses_succeeded == original.num_uses_succeeded + 2
        assert repaired.num_uses_failed == original.num_uses_failed + 1
        assert Process.objects.filter(id__in=process_ids, binary=repaired, exit_code=0).count() == len(process_ids)


def test_hook_resolution_preserves_registered_binary_installations(
    initialized_archive,
    recursive_test_site,
    hermetic_lib_dir,
    tmp_path,
):
    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import cli_env, parse_jsonl_output

    # A migrated collection can already contain several installations of one
    # tool. A real hook's derived.env must add its exact installation without
    # looking up only the name or rewriting previous Process provenance.
    # wget's executable shebang resolves python3. Use a clean resolver cache so
    # an unrelated cached "python" entry cannot make this assertion pass.
    # Keep both registered paths distinct from the hook's interpreter. On
    # Linux the hook can legitimately resolve sys.executable itself; registering
    # it here would reuse that exact installation instead of creating a third.
    registered_paths = [tmp_path / "python-original", tmp_path / "python-alternate"]
    for path in registered_paths:
        path.symlink_to(sys.executable)
    original = {}
    for abspath in registered_paths:
        result = run_archivebox_cmd(
            ["binary", "create", "--name=python3", f"--abspath={abspath}", f"--version={sys.version.split()[0]}"],
            cwd=initialized_archive,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        record = next(row for row in parse_jsonl_output(result.stdout) if row.get("type") == "Binary")
        original[record["id"]] = (record["abspath"], record["version"], record["sha256"])
    assert len(original) == 2
    url = recursive_test_site["root_url"]
    result = run_archivebox_cmd(
        ["add", "--plugins=wget", url],
        cwd=initialized_archive,
        env=cli_env(wget=True, ABXPKG_LIB_DIR=str(hermetic_lib_dir)),
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get(url=url)
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        assert snapshot.archiveresult_set.filter(plugin="wget", status="succeeded").exists()
        assert any("Root" in file.read_text(errors="ignore") for file in (snapshot.output_dir / "wget").rglob("*.html"))
        for binary_id, identity in original.items():
            binary = Binary.objects.get(pk=binary_id)
            assert (binary.abspath, binary.version, binary.sha256) == identity
        resolved = Binary.objects.filter(name="python3").exclude(pk__in=original)
        assert resolved.exists()
        assert Process.objects.filter(binary__in=resolved, process_type=Process.TypeChoices.BINARY, exit_code=0).exists()

        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from archivebox.services.binary_service import project_abxpkg_derived_cache_to_db

        before = dict(Binary.objects.values_list("id", "modified_at"))
        process_ids = set(Process.objects.values_list("id", flat=True))
        with CaptureQueriesContext(connection) as queries:
            project_abxpkg_derived_cache_to_db(hermetic_lib_dir)
        binary_reads = [query["sql"] for query in queries if 'FROM "machine_binary"' in query["sql"]]
        assert len(binary_reads) == 1, binary_reads
        assert not any(query["sql"].startswith('UPDATE "machine_binary"') for query in queries), queries.captured_queries
        assert dict(Binary.objects.values_list("id", "modified_at")) == before
        assert set(Process.objects.values_list("id", flat=True)) == process_ids

        # Only unchanged records are skipped. A queued installation must still
        # reconcile from the real resolver cache and retain its identity/history.
        from django.utils import timezone

        recovered = resolved.first()
        assert recovered is not None
        previous_attempts = recovered.process_set.count()
        Binary.objects.filter(pk=recovered.pk).update(status=Binary.StatusChoices.QUEUED, retry_at=timezone.now(), binprovider="")
        project_abxpkg_derived_cache_to_db(hermetic_lib_dir)
        recovered.refresh_from_db()
        assert recovered.status == Binary.StatusChoices.INSTALLED
        assert recovered.retry_at is None
        assert recovered.binprovider
        assert recovered.process_set.count() == previous_attempts + 1


def test_warm_crawl_reuses_installed_binary(initialized_archive, recursive_test_site, hermetic_lib_dir):
    from archivebox.core.models import Snapshot
    from archivebox.tests.conftest import cli_env

    env = cli_env(wget=True, ABXPKG_LIB_DIR=str(hermetic_lib_dir))
    first_ids = None
    for attempt in range(2):
        result = run_archivebox_cmd(
            ["add", "--no-only-new", "--plugins=wget", recursive_test_site["root_url"]],
            cwd=initialized_archive,
            env=env,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        with use_archivebox_db(initialized_archive):
            assert (
                Snapshot.objects.filter(archiveresult__plugin="wget", archiveresult__status="succeeded").distinct().count() == attempt + 1
            )
            installs = Process.objects.filter(process_type=Process.TypeChoices.BINARY, binary__name="wget")
            assert installs.filter(exit_code=0).exists()
            if not attempt:
                first_ids = set(installs.values_list("id", flat=True))
            else:
                assert first_ids is not None
                assert set(installs.values_list("id", flat=True)) == first_ids
