"""A failed optional dependency must not stop unrelated real captures."""

import pytest
import json
import shutil

from abx_plugins import get_plugins_dir
from pathlib import Path

from archivebox.config import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.machine.models import Binary, Process
from archivebox.tests.conftest import cli_env, run_archivebox_cmd
from archivebox.tests.test_orm_helpers import use_archivebox_db


@pytest.mark.django_db(transaction=True)
def test_add_preserves_failed_dependency_and_captures_healthy_plugin(initialized_archive, tmp_path, httpserver):
    # Use the supported collection override, keeping the real hook and all
    # healthy dependencies. Only the deliberately absent binary is env-only;
    # searching remote package managers cannot make this fixture available.
    plugin_dir = initialized_archive / CONSTANTS.CUSTOM_PLUGINS_DIR_NAME / "ytdlp"
    shutil.copytree(Path(get_plugins_dir()) / "ytdlp", plugin_dir)
    manifest_path = plugin_dir / "config.json"
    manifest = json.loads(manifest_path.read_text())
    missing_dependency = next(item for item in manifest["required_binaries"] if item["name"] == "{YTDLP_BINARY}")
    missing_dependency["binproviders"] = "env"
    manifest_path.write_text(json.dumps(manifest))
    missing_binary = tmp_path / "missing-yt-dlp"
    env = cli_env(YTDLP_BINARY=str(missing_binary))
    installed = run_archivebox_cmd(["install", "ytdlp"], cwd=initialized_archive, env=env)
    assert installed.returncode != 0
    assert "BinaryInstallError:" in installed.stderr
    assert missing_binary.name in installed.stderr
    install_error = f"Unable to install binary {missing_binary.name} via providers env."
    assert install_error in installed.stderr
    with use_archivebox_db(initialized_archive):
        installs = list(Process.objects.filter(process_type=Process.TypeChoices.BINARY, binary__name="missing-yt-dlp"))
        assert installs
        assert all(
            process.status == Process.StatusChoices.EXITED and process.exit_code == 1 and process.ended_at for process in installs
        ), [(str(process.id), process.status, process.exit_code, process.ended_at) for process in installs]
    content = "<html><body>Healthy ArchiveBox capture despite missing yt-dlp.</body></html>"
    httpserver.expect_request("/index.html").respond_with_data(content, content_type="text/html")
    result = run_archivebox_cmd(
        ["add", "--plugins=ytdlp,wget", httpserver.url_for("/index.html")],
        cwd=initialized_archive,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with use_archivebox_db(initialized_archive):
        snapshot = Snapshot.objects.get()
        assert snapshot.status == Snapshot.StatusChoices.SEALED
        failed_hook = ArchiveResult.objects.get(snapshot=snapshot, plugin="ytdlp")
        assert failed_hook.status == ArchiveResult.StatusChoices.FAILED
        assert failed_hook.process.exit_code == 1
        assert failed_hook.process.status == Process.StatusChoices.EXITED
        assert failed_hook.process.ended_at is not None
        # abxpkg must load the explicit path, never install a replacement
        # using its basename. The install and hook failures are distinct.
        assert failed_hook.process.env["YTDLP_BINARY"] == str(missing_binary)
        assert f"Unable to load binary {missing_binary} via providers env." in failed_hook.process.stderr
        assert Binary.objects.get(name=missing_binary.name).binproviders == "env"
        wget = ArchiveResult.objects.get(snapshot=snapshot, plugin="wget")
        assert wget.status == ArchiveResult.StatusChoices.SUCCEEDED
        assert wget.process.exit_code == 0
        assert (snapshot.output_dir / wget.output_str).read_text() == content
        installs = Process.objects.filter(process_type=Process.TypeChoices.BINARY, binary__name="missing-yt-dlp")
        assert installs.exists()
        assert all(install_error in process.stderr and str(missing_binary) in process.stderr for process in installs)
        assert all(
            process.status == Process.StatusChoices.EXITED and process.exit_code == 1 and process.ended_at for process in installs
        ), list(installs.values("id", "status", "exit_code", "started_at", "ended_at", "cmd", "stderr"))
