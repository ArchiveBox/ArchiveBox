import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SEED_SCRIPT = Path(__file__).parents[2] / "bin" / "docker_lib_seed.py"


def run_seed_script(*args: Path | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SEED_SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60)


def make_seed(seed_dir: Path) -> None:
    """A lib dir shaped like the image's: per-package roots, extensions, browsers, links and abxpkg caches."""
    tool = seed_dir / "uv" / "packages" / "tool" / "venv" / "bin" / "tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho tool ran\n")
    tool.chmod(0o755)
    (seed_dir / "uv" / "packages" / "old" / "venv").mkdir(parents=True)
    (seed_dir / "uv" / "derived.env").write_text("ABXPKG_DERIVED_CACHE='{}'\n")
    (seed_dir / "uv" / "packages" / "tool" / "derived.env").write_text("ABXPKG_DERIVED_CACHE='{}'\n")
    (seed_dir / "env" / "bin").mkdir(parents=True)
    (seed_dir / "env" / "bin" / "tool").symlink_to(tool)
    extension = seed_dir / "chromewebstore" / "extensions" / "abc__ext"
    extension.mkdir(parents=True)
    (extension / "manifest.json").write_text("{}\n")
    (seed_dir / "chromewebstore" / "extensions" / "ext.extension.json").write_text("{}\n")
    browser = seed_dir / "puppeteer" / "cache" / "chrome" / "linux-1"
    browser.mkdir(parents=True)
    (browser / "chrome").write_text("binary\n")
    (seed_dir / "puppeteer" / "bin").mkdir()
    (seed_dir / "puppeteer" / "bin" / "chromium").symlink_to("../cache/chrome/linux-1/chrome")
    (seed_dir / "cache" / "uv").mkdir(parents=True)
    (seed_dir / "cache" / "uv" / "wheel").write_text("build cache\n")


def test_sync_links_package_files_into_writable_directories(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"

    synced = run_seed_script("sync", seed_dir, lib_dir)

    assert synced.returncode == 0, synced.stderr
    # abxpkg writes caches and installs new packages into these.
    for directory in (
        "uv",
        "uv/packages",
        "uv/packages/tool",
        "env/bin",
        "chromewebstore/extensions",
        "chromewebstore/extensions/abc__ext",
        "puppeteer/bin",
        "puppeteer/cache/chrome",
        "cache",
    ):
        path = lib_dir / directory
        assert path.is_dir() and not path.is_symlink(), directory
    # Package files stay in the seed.
    for linked in (
        "uv/packages/tool/venv",
        "env/bin/tool",
        "chromewebstore/extensions/abc__ext/manifest.json",
        "chromewebstore/extensions/ext.extension.json",
        "puppeteer/cache/chrome/linux-1",
        "puppeteer/bin/chromium",
    ):
        assert os.readlink(lib_dir / linked) == str(seed_dir / linked), linked
    tool_run = subprocess.run([lib_dir / "uv" / "packages" / "tool" / "venv" / "bin" / "tool"], capture_output=True, text=True)
    assert tool_run.stdout == "tool ran\n"
    assert (lib_dir / "puppeteer" / "bin" / "chromium").read_text() == "binary\n"
    # abxpkg rebuilds its caches; package manager caches are the collection's own.
    assert not list(lib_dir.rglob("derived.env"))
    assert list((lib_dir / "cache").iterdir()) == []


def test_sync_follows_a_new_seed_and_keeps_what_was_installed_at_runtime(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"
    assert run_seed_script("sync", seed_dir, lib_dir).returncode == 0
    # abxpkg writes its cache into every package dir it loads.
    (lib_dir / "uv" / "packages" / "tool" / "derived.env").write_text("rebuilt\n")
    (lib_dir / "uv" / "packages" / "old" / "derived.env").write_text("rebuilt\n")
    runtime_package = lib_dir / "uv" / "packages" / "runtime"
    (runtime_package / "venv").mkdir(parents=True)
    # A runtime install of a package the next image also ships keeps precedence.
    (seed_dir / "uv" / "packages" / "runtime" / "venv").mkdir(parents=True)
    (seed_dir / "uv" / "packages" / "runtime" / "lockfile").write_text("seed\n")

    # The next image drops one package and ships another.
    shutil.rmtree(seed_dir / "uv" / "packages" / "old")
    (seed_dir / "uv" / "packages" / "new" / "venv").mkdir(parents=True)
    shutil.rmtree(seed_dir / "uv" / "packages" / "tool" / "venv")
    synced = run_seed_script("sync", seed_dir, lib_dir)

    assert synced.returncode == 0, synced.stderr
    assert synced.stderr == ""
    assert not (lib_dir / "uv" / "packages" / "old").exists()
    assert os.readlink(lib_dir / "uv" / "packages" / "new" / "venv") == str(seed_dir / "uv" / "packages" / "new" / "venv")
    assert not (lib_dir / "uv" / "packages" / "tool" / "venv").is_symlink()
    assert (lib_dir / "uv" / "packages" / "tool" / "derived.env").read_text() == "rebuilt\n"
    assert sorted(path.name for path in runtime_package.iterdir()) == ["venv"]
    assert not (runtime_package / "venv").is_symlink()


def test_sync_replaces_links_to_the_seed_or_nowhere_and_keeps_other_links(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    seed_entries = sorted(path.name for path in seed_dir.iterdir())

    # Older images linked DATA_DIR/lib to the seed itself.
    old_image_data = tmp_path / "old-image-data"
    old_image_data.mkdir()
    (old_image_data / "lib").symlink_to(seed_dir)
    old_image_lib = old_image_data / "lib" / "machine"
    synced = run_seed_script("sync", seed_dir, old_image_lib)
    assert synced.returncode == 0, synced.stderr
    assert "Replacing the link" in synced.stderr
    assert not (old_image_data / "lib").is_symlink()
    assert (old_image_lib / "uv" / "packages" / "tool" / "venv").is_symlink()
    assert sorted(path.name for path in seed_dir.iterdir()) == seed_entries

    # `archivebox install` outside Docker links it to a host path.
    host_data = tmp_path / "host-data"
    host_data.mkdir()
    (host_data / "lib").symlink_to(tmp_path / "missing-host-lib")
    assert run_seed_script("sync", seed_dir, host_data / "lib" / "machine").returncode == 0
    assert not (host_data / "lib").is_symlink()
    assert not (tmp_path / "missing-host-lib").exists()

    # A link to a directory of the user's own is followed.
    elsewhere = tmp_path / "other-disk"
    elsewhere.mkdir()
    linked_data = tmp_path / "linked-data"
    linked_data.mkdir()
    (linked_data / "lib").symlink_to(elsewhere)
    assert run_seed_script("sync", seed_dir, linked_data / "lib" / "machine").returncode == 0
    assert (linked_data / "lib").is_symlink()
    assert (elsewhere / "machine" / "uv" / "packages" / "tool" / "venv").is_symlink()


def test_sync_leaves_a_lib_dir_inside_the_seed_alone(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    seed_entries = sorted(str(path.relative_to(seed_dir)) for path in seed_dir.rglob("*"))

    synced = run_seed_script("sync", seed_dir, seed_dir)

    assert synced.returncode == 0, synced.stderr
    assert sorted(str(path.relative_to(seed_dir)) for path in seed_dir.rglob("*")) == seed_entries


def test_prepare_lets_every_uid_read_the_seed_and_changes_only_what_it_must(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    private_file = seed_dir / "puppeteer" / "cache" / "chrome" / "linux-1" / "chrome"
    private_file.chmod(0o600)
    private_dir = seed_dir / "chromewebstore" / "extensions" / "abc__ext"
    private_dir.chmod(0o700)
    owner_executable = seed_dir / "chromewebstore" / "extensions" / "ext.extension.json"
    owner_executable.chmod(0o744)
    tool = seed_dir / "uv" / "packages" / "tool" / "venv" / "bin" / "tool"
    # chmod updates ctime even when the mode stays the same.
    untouched = {path: path.lstat().st_ctime_ns for path in (tool, owner_executable)}

    prepared = run_seed_script("prepare", seed_dir)

    assert prepared.returncode == 0, prepared.stderr
    assert "Made 2 entries" in prepared.stderr
    assert private_file.stat().st_mode & 0o777 == 0o644
    assert private_dir.stat().st_mode & 0o777 == 0o755
    assert owner_executable.stat().st_mode & 0o777 == 0o744
    assert tool.stat().st_mode & 0o777 == 0o755
    assert (seed_dir / "env" / "bin" / "tool").is_symlink()
    assert {path: path.lstat().st_ctime_ns for path in untouched} == untouched


def test_concurrent_syncs_on_one_collection_all_succeed(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    for index in range(40):
        (seed_dir / "uv" / "packages" / f"package-{index}" / "venv").mkdir(parents=True)
    lib_dir = tmp_path / "data" / "lib" / "machine"

    def sync_four_at_once() -> list[subprocess.CompletedProcess[str]]:
        command = [sys.executable, str(SEED_SCRIPT), "sync", str(seed_dir), str(lib_dir)]
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        results = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=60)
            results.append(subprocess.CompletedProcess(command, process.returncode, stdout, stderr))
        return results

    # Containers starting together on a new collection, then after an image update dropped half the packages.
    first_starts = sync_four_at_once()
    for index in range(0, 40, 2):
        shutil.rmtree(seed_dir / "uv" / "packages" / f"package-{index}")
    later_starts = sync_four_at_once()

    for result in [*first_starts, *later_starts]:
        assert result.returncode == 0, result.stderr
    packages = sorted(path.name for path in (lib_dir / "uv" / "packages").iterdir())
    assert packages == sorted(path.name for path in (seed_dir / "uv" / "packages").iterdir())


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write any directory")
def test_sync_stops_for_root_when_a_directory_belongs_to_another_user(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"
    assert run_seed_script("sync", seed_dir, lib_dir).returncode == 0
    # A directory made under a previous PUID, with nothing left for sync to create or remove.
    foreign_dir = lib_dir / "puppeteer" / "bin"
    foreign_dir.chmod(0o555)
    try:
        synced = run_seed_script("sync", seed_dir, lib_dir)
    finally:
        foreign_dir.chmod(0o755)

    assert synced.returncode == 75
    assert str(foreign_dir) in synced.stderr
