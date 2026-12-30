"""Real filesystem boundaries for scheduled artifact deletion."""

import pytest

from archivebox.base_models.models import ModelWithOutputDir

# Deletion checks the configured primary archive before touching output files.
pytestmark = pytest.mark.django_db(transaction=True)


def test_delete_unlinks_cyclic_final_symlink_without_resolving_it(tmp_path):
    path = tmp_path / "loop"
    path.symlink_to(path.name)

    ModelWithOutputDir.delete_output_paths([path])

    assert not path.is_symlink()
    assert not path.exists()


def test_delete_rejects_intermediate_symlink_escape(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-deletion-root")
    sentinel = outside / "saved.txt"
    sentinel.write_bytes(b"must remain outside the collection")
    alias = tmp_path / "outside"
    alias.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="outside DATA_DIR"):
        ModelWithOutputDir.delete_output_paths([alias / sentinel.name])

    assert sentinel.read_bytes() == b"must remain outside the collection"
    assert alias.is_symlink()


def test_delete_rejects_intermediate_link_to_another_archive_owner():
    from archivebox.config import CONSTANTS

    alias = CONSTANTS.USERS_DIR / "archive-delete-target" / "snapshots"
    other = CONSTANTS.USERS_DIR / "archive-delete-other" / "snapshots"
    alias.parent.mkdir(parents=True, exist_ok=True)
    other.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(other, target_is_directory=True)
    saved = other / "index.html"
    saved.write_bytes(b"keep archive")
    with pytest.raises(ValueError, match="archive owner"):
        ModelWithOutputDir.delete_output_paths([alias / saved.name])
    assert saved.read_bytes() == b"keep archive"


def test_delete_only_unlinks_final_symlink_to_external_directory(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("external-final-target")
    sentinel = outside / "saved.txt"
    sentinel.write_bytes(b"preserve target")
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)

    ModelWithOutputDir.delete_output_paths([alias])

    assert not alias.is_symlink()
    assert sentinel.read_bytes() == b"preserve target"


def test_delete_removes_real_file_directory_and_dangling_link(tmp_path):
    file = tmp_path / "saved.txt"
    file.write_bytes(b"saved")
    directory = tmp_path / "capture"
    directory.mkdir()
    (directory / "saved.txt").write_bytes(b"captured")
    dangling = tmp_path / "dangling"
    dangling.symlink_to("missing-target")
    missing = tmp_path / "missing-parent" / "missing"

    ModelWithOutputDir.delete_output_paths([file, directory, dangling, missing, file, directory])

    assert not file.exists()
    assert not directory.exists()
    assert not dangling.is_symlink()
    assert not missing.exists()


def test_delete_rejects_collection_root_and_parent_traversal(tmp_path, tmp_path_factory):
    sentinel = tmp_path / "saved.txt"
    sentinel.write_bytes(b"keep collection")
    with pytest.raises(ValueError, match="outside DATA_DIR"):
        ModelWithOutputDir.delete_output_paths([tmp_path])
    assert sentinel.read_bytes() == b"keep collection"
    outside = tmp_path_factory.mktemp("parent-traversal")
    external = outside / "saved.txt"
    external.write_bytes(b"keep external")
    traversal = tmp_path / ".." / outside.name / external.name
    with pytest.raises(ValueError, match="outside DATA_DIR"):
        ModelWithOutputDir.delete_output_paths([traversal])
    assert external.read_bytes() == b"keep external"


def test_delete_result_without_plugin_preserves_snapshot_files_and_refreshes_index(snapshot):
    from archivebox.core.models import ArchiveResult

    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="", status="succeeded", output_size=42)
    result_id = str(result.pk)
    ArchiveResult.refresh_snapshot_output_sizes({snapshot.pk})
    snapshot.refresh_from_db()
    assert snapshot.output_size == 42
    snapshot.write_index_jsonl()
    index = snapshot.output_dir / "index.jsonl"
    assert result_id in index.read_text()
    sentinel = snapshot.output_dir / "saved.txt"
    sentinel.write_bytes(b"keep snapshot")

    result.delete()

    snapshot.refresh_from_db()
    assert snapshot.output_size == 0
    assert result_id not in index.read_text()
    assert sentinel.read_bytes() == b"keep snapshot"


def test_crawl_deletion_does_not_hold_locks_during_removal(snapshot, api_token, client):
    import os
    import sys

    from django.db import connection
    from django_model_workers.claims import lifecycle_locks_held
    from archivebox.tests.conftest import api_client_request

    path = snapshot.output_dir
    path.mkdir(parents=True, exist_ok=True)
    (path / "saved.txt").write_bytes(b"saved")
    observations = []

    def observe_removal(frame, event, arg):
        if event == "c_call" and arg in (os.rmdir, os.unlink):
            observations.append((connection.in_atomic_block, lifecycle_locks_held()))

    previous = sys.getprofile()
    sys.setprofile(observe_removal)
    try:
        response = api_client_request(client, "delete", f"/api/v1/crawls/crawl/{snapshot.crawl_id}", api_token=api_token)
    finally:
        sys.setprofile(previous)
    assert response.status_code == 200, response.content
    assert list(path.iterdir()) == [path / "DELETED_AT.txt"]
    assert observations and set(observations) == {(False, False)}


def test_crawl_delete_rejects_result_outside_snapshot(snapshot):
    from archivebox.core.models import ArchiveResult

    result = ArchiveResult.objects.create(snapshot=snapshot, plugin="../other", status="succeeded")
    snapshot.output_dir.mkdir(parents=True, exist_ok=True)
    sibling = snapshot.output_dir.parent / "other"
    sibling.mkdir()
    sentinel = sibling / "saved.txt"
    sentinel.write_bytes(b"keep sibling")

    with pytest.raises(ValueError, match="plugin"):
        snapshot.crawl.delete()

    assert ArchiveResult.objects.filter(pk=result.pk).exists()
    assert snapshot.output_dir.is_dir()
    assert sentinel.read_bytes() == b"keep sibling"


def test_scheduled_deletion_preserves_unsafe_row_and_continues_next_page(admin_user, tmp_path_factory):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://archivebox.io/tests/delete", created_by=admin_user)
    unsafe = Snapshot.objects.create(
        url=crawl.urls,
        crawl=crawl,
        status="deleting",
        fs_version=Snapshot._fs_current_version(),
    )
    outside = tmp_path_factory.mktemp("outside-queued-deletion")
    path = unsafe.output_dir
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    path.parent.symlink_to(outside, target_is_directory=True)
    external = outside / path.name
    external.mkdir()
    (external / "saved.txt").write_bytes(b"preserve outside")
    safe = Snapshot.objects.create(
        url="https://docs.archivebox.io/tests/delete",
        crawl=crawl,
        status="deleting",
        fs_version=Snapshot._fs_current_version(),
    )
    safe_path = safe.output_dir
    safe_path.mkdir(parents=True)
    (safe_path / "saved.txt").write_bytes(b"remove this capture")

    from archivebox.workers.archive_jobs import archive_job_progress

    def queued_deletions():
        return next(row for row in archive_job_progress() if row["label"] == "Deleting snapshots")

    assert queued_deletions()["total"] == 2
    Snapshot.delete_requested(batch_size=1, drain=True)
    assert queued_deletions()["total"] == 1 and queued_deletions()["queued"]

    assert Snapshot.objects.filter(pk=unsafe.pk, status="deleting").exists()
    assert (external / "saved.txt").read_bytes() == b"preserve outside"
    assert not Snapshot.objects.filter(pk=safe.pk).exists()
    assert list(safe_path.iterdir()) == [safe_path / "DELETED_AT.txt"]


@pytest.mark.parametrize("recreate_root", [False, True])
def test_scheduled_deletion_verifies_root_after_real_rmdir_race(admin_user, recreate_root):
    import os
    import shutil
    import sys

    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://archivebox.io/tests/rmdir-race", created_by=admin_user)
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status="deleting", fs_version=Snapshot._fs_current_version())
    # The snapshot root retains its marker. Race the actual plugin subtree removal.
    path = snapshot.output_dir / "wget"
    path.mkdir(parents=True)
    removed = False
    rmdir_failed = False
    recreated = False

    def coordinate_real_filesystem_race(frame, event, arg):
        nonlocal removed, rmdir_failed, recreated
        if arg is not os.rmdir or frame.f_globals is not vars(shutil):
            return
        if event == "c_call" and not removed:
            # The root is empty, so this is rmtree's only rmdir. Observe
            # the actual syscall boundary instead of a private shutil line.
            path.rmdir()
            removed = True
        elif event == "c_exception" and removed:
            rmdir_failed = True
            if recreate_root:
                path.mkdir()
                (path / "new.txt").write_text("must remain queued")
                recreated = True

    assert sys.getprofile() is None
    try:
        sys.setprofile(coordinate_real_filesystem_race)
        Snapshot.delete_requested(batch_size=1)
    finally:
        sys.setprofile(None)

    assert removed and rmdir_failed
    assert Snapshot.objects.filter(pk=snapshot.pk, status="deleting").exists() is recreate_root
    if recreate_root:
        assert recreated
        assert (path / "new.txt").read_text() == "must remain queued"
    else:
        assert not path.exists()


def test_scheduled_deletion_retains_row_on_real_permission_error(admin_user):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://archivebox.io/tests/delete-permission", created_by=admin_user)
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, status="deleting", fs_version=Snapshot._fs_current_version())
    path = snapshot.output_dir
    path.mkdir(parents=True)
    saved = path / "saved.txt"
    saved.write_text("retain on error")
    path.chmod(0o500)
    try:
        Snapshot.delete_requested(batch_size=1)
        assert Snapshot.objects.filter(pk=snapshot.pk, status="deleting").exists()
        assert saved.read_text() == "retain on error"
    finally:
        path.chmod(0o700)
