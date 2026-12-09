import json
import os
import subprocess
import sys
from pathlib import Path

SEED_SCRIPT = Path(__file__).parents[2] / "bin" / "docker_lib_seed.py"


def run_seed_script(*args: Path | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SEED_SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60)


def make_seed(seed_dir: Path) -> None:
    """A lib dir shaped like the image's: absolute paths in text, links and abxpkg caches."""
    (seed_dir / "uv" / "venv" / "bin").mkdir(parents=True)
    (seed_dir / "env" / "bin").mkdir(parents=True)
    (seed_dir / "pnpm" / "node_modules" / ".bin").mkdir(parents=True)
    tool = seed_dir / "uv" / "venv" / "bin" / "tool"
    tool.write_text(f"#!{seed_dir}/uv/venv/bin/python3\nimport sys\n")
    tool.chmod(0o755)
    (seed_dir / "pnpm" / ".modules.yaml").write_text(f"virtualStoreDir: {seed_dir}/pnpm/node_modules/.pnpm\nother: {seed_dir}-other/x\n")
    (seed_dir / "pnpm" / "node_modules" / ".bin" / "shim").write_text(f'exec node "{seed_dir}/pnpm/node_modules/pkg/cli.js"\n')
    (seed_dir / "uv" / "binary.bin").write_bytes(b"\x7fELF\0" + str(seed_dir).encode())
    (seed_dir / "env" / "bin" / "tool").symlink_to(tool)
    (seed_dir / "env" / "bin" / "relative").symlink_to("../../uv/venv/bin/tool")
    (seed_dir / "env" / "derived.env").write_text(f"ABXPKG_DERIVED_CACHE='{{\"{seed_dir}/env/bin/tool\": {{}}}}'\n")
    (seed_dir / "cache" / "uv").mkdir(parents=True)


def test_sync_copies_the_seed_once_and_relocates_its_paths(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"

    prepared = run_seed_script("prepare", seed_dir)
    assert prepared.returncode == 0, prepared.stderr
    copied = run_seed_script("sync", seed_dir, lib_dir)
    assert copied.returncode == 0, copied.stderr
    assert "Copied dependencies" in copied.stderr

    assert (lib_dir / "uv" / "venv" / "bin" / "tool").read_text().startswith(f"#!{lib_dir}/uv/venv/bin/python3\n")
    assert os.access(lib_dir / "uv" / "venv" / "bin" / "tool", os.X_OK)
    modules = (lib_dir / "pnpm" / ".modules.yaml").read_text()
    assert f"virtualStoreDir: {lib_dir}/pnpm/node_modules/.pnpm\n" in modules
    # Only the seed path itself is rewritten, not paths it is a prefix of.
    assert f"other: {seed_dir}-other/x\n" in modules
    assert (lib_dir / "pnpm" / "node_modules" / ".bin" / "shim").read_text() == f'exec node "{lib_dir}/pnpm/node_modules/pkg/cli.js"\n'
    assert (lib_dir / "uv" / "binary.bin").read_bytes() == (seed_dir / "uv" / "binary.bin").read_bytes()
    assert os.readlink(lib_dir / "env" / "bin" / "tool") == str(lib_dir / "uv" / "venv" / "bin" / "tool")
    assert os.readlink(lib_dir / "env" / "bin" / "relative") == "../../uv/venv/bin/tool"
    assert not (lib_dir / "env" / "derived.env").exists()
    seed_info = json.loads((seed_dir / ".archivebox-lib-seed.json").read_text())
    assert json.loads((lib_dir / ".archivebox-lib-seed.json").read_text()) == seed_info

    # abxpkg rebuilds its caches and dependencies installed later stay put.
    (lib_dir / "env" / "derived.env").write_text("rebuilt\n")
    (lib_dir / "uv" / "installed-later").write_text("kept\n")
    unchanged = run_seed_script("sync", seed_dir, lib_dir)
    assert unchanged.returncode == 0, unchanged.stderr
    assert unchanged.stderr == ""
    assert (lib_dir / "env" / "derived.env").read_text() == "rebuilt\n"
    assert (lib_dir / "uv" / "installed-later").read_text() == "kept\n"


def test_seed_identity_ignores_timestamps_and_caches_but_not_contents(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    assert run_seed_script("prepare", seed_dir).returncode == 0
    first_id = json.loads((seed_dir / ".archivebox-lib-seed.json").read_text())["id"]

    os.utime(seed_dir / "pnpm" / ".modules.yaml", (0, 0))
    (seed_dir / "env" / "derived.env").write_text("another build's cache\n")
    (seed_dir / "cache" / "uv" / "entry").write_text("another build's cache\n")
    assert run_seed_script("prepare", seed_dir).returncode == 0
    assert json.loads((seed_dir / ".archivebox-lib-seed.json").read_text())["id"] == first_id

    (seed_dir / "uv" / "venv" / "bin" / "new-tool").write_text("#!/bin/sh\n")
    assert run_seed_script("prepare", seed_dir).returncode == 0
    assert json.loads((seed_dir / ".archivebox-lib-seed.json").read_text())["id"] != first_id


def test_sync_replaces_a_copy_of_another_seed(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"
    assert run_seed_script("prepare", seed_dir).returncode == 0
    assert run_seed_script("sync", seed_dir, lib_dir).returncode == 0
    (lib_dir / "uv" / "installed-later").write_text("from the previous image\n")
    # Some package managers install read-only trees; their owner still replaces them.
    (lib_dir / "uv" / "read-only").mkdir()
    (lib_dir / "uv" / "read-only" / "file").write_text("x\n")
    (lib_dir / "uv" / "read-only").chmod(0o555)

    (seed_dir / "uv" / "venv" / "bin" / "new-tool").write_text("#!/bin/sh\n")
    assert run_seed_script("prepare", seed_dir).returncode == 0
    recopied = run_seed_script("sync", seed_dir, lib_dir)

    assert recopied.returncode == 0, recopied.stderr
    assert (lib_dir / "uv" / "venv" / "bin" / "new-tool").is_file()
    assert not (lib_dir / "uv" / "installed-later").exists()
    assert not (lib_dir / "uv" / "read-only").exists()


def test_sync_refuses_a_lib_dir_it_did_not_create(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    lib_dir = tmp_path / "data" / "lib" / "machine"
    lib_dir.mkdir(parents=True)
    (lib_dir / "user-file").write_text("mine\n")
    assert run_seed_script("prepare", seed_dir).returncode == 0

    refused = run_seed_script("sync", seed_dir, lib_dir)

    assert refused.returncode == 1
    assert "already contains files that were not copied from the image" in refused.stderr
    assert sorted(path.name for path in lib_dir.iterdir()) == ["user-file"]
    assert (lib_dir / "user-file").read_text() == "mine\n"


def test_sync_replaces_links_to_the_seed_or_nowhere_and_keeps_other_links(tmp_path):
    seed_dir = tmp_path / "seed"
    make_seed(seed_dir)
    assert run_seed_script("prepare", seed_dir).returncode == 0

    # Older images linked DATA_DIR/lib to the seed itself.
    old_image_data = tmp_path / "old-image-data"
    old_image_data.mkdir()
    (old_image_data / "lib").symlink_to(seed_dir)
    old_image_lib = old_image_data / "lib" / "machine"
    assert run_seed_script("sync", seed_dir, old_image_lib).returncode == 0
    assert not (old_image_data / "lib").is_symlink()
    assert (old_image_lib / ".archivebox-lib-seed.json").is_file()
    assert sorted(path.name for path in seed_dir.iterdir()) == sorted(
        [".archivebox-lib-seed.json", "cache", "env", "pnpm", "uv"],
    )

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
    assert (elsewhere / "machine" / ".archivebox-lib-seed.json").is_file()
