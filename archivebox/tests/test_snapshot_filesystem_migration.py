from pathlib import Path

import pytest
from django.db import connection

from archivebox.config import CONSTANTS
from archivebox.core.models import Snapshot, SnapshotMigrationError


pytestmark = pytest.mark.django_db(transaction=True)


def _make_legacy_snapshot(snapshot: Snapshot) -> tuple[Path, Path]:
    current_dir = snapshot.get_storage_path_for_version()
    legacy_dir = CONSTANTS.ARCHIVE_DIR / snapshot.timestamp
    Snapshot.objects.filter(pk=snapshot.pk).update(fs_version="0.8.0")
    snapshot.refresh_from_db()
    current_dir.mkdir(parents=True, exist_ok=True)
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "unknown" / "nested").mkdir(parents=True)
    (legacy_dir / "unknown" / "payload.bin").write_bytes(b"filesystem migration payload\x00\xff")
    return legacy_dir, current_dir


def test_ordinary_snapshot_save_does_not_migrate_directories(snapshot):
    legacy_dir, current_dir = _make_legacy_snapshot(snapshot)

    snapshot.title = "Metadata-only update"
    snapshot.save()
    snapshot.refresh_from_db()

    assert snapshot.fs_version == "0.8.0"
    assert legacy_dir.exists()
    assert not (current_dir / "unknown" / "payload.bin").exists()


def test_filesystem_migration_repairs_crawl_link(snapshot):
    legacy_dir, current_dir = _make_legacy_snapshot(snapshot)
    crawl_link = Path(snapshot.crawl.output_dir) / "snapshots" / Snapshot.extract_domain_from_url(snapshot.url) / str(snapshot.id)
    crawl_link.unlink(missing_ok=True)

    snapshot.migrate_filesystem_to_current_version()
    snapshot.refresh_from_db()

    assert snapshot.fs_version == snapshot.filesystem.current
    assert not legacy_dir.exists()
    assert (current_dir / "unknown" / "payload.bin").read_bytes() == b"filesystem migration payload\x00\xff"
    assert crawl_link.is_symlink()
    assert crawl_link.resolve() == current_dir.resolve()


def test_filesystem_migration_resumes_after_shutdown_before_cleanup(snapshot, monkeypatch):
    legacy_dir, current_dir = _make_legacy_snapshot(snapshot)
    real_cleanup = Snapshot._cleanup_old_migration_dir

    def simulate_shutdown_before_cleanup(self, old_dir, new_dir):
        raise RuntimeError("simulated shutdown")

    monkeypatch.setattr(Snapshot, "_cleanup_old_migration_dir", simulate_shutdown_before_cleanup)
    with pytest.raises(RuntimeError, match="simulated shutdown"):
        snapshot.migrate_filesystem_to_current_version()
    snapshot.refresh_from_db()

    assert snapshot.fs_version == "0.8.0"
    assert legacy_dir.exists()
    assert (current_dir / "unknown" / "payload.bin").read_bytes() == b"filesystem migration payload\x00\xff"

    monkeypatch.setattr(Snapshot, "_cleanup_old_migration_dir", real_cleanup)
    snapshot.migrate_filesystem_to_current_version()
    snapshot.refresh_from_db()

    assert snapshot.fs_version == snapshot.filesystem.current
    assert not legacy_dir.exists()
    assert (current_dir / "unknown" / "payload.bin").read_bytes() == b"filesystem migration payload\x00\xff"


def test_filesystem_migration_cleans_legacy_source_when_version_is_current(snapshot, monkeypatch):
    legacy_dir, current_dir = _make_legacy_snapshot(snapshot)
    monkeypatch.setattr(Snapshot, "_cleanup_old_migration_dir", lambda *_args: True)
    snapshot.migrate_filesystem_to_current_version()
    snapshot.refresh_from_db()
    assert snapshot.fs_version == snapshot.filesystem.current
    assert legacy_dir.exists()

    monkeypatch.undo()
    snapshot.migrate_filesystem_to_current_version()

    assert not legacy_dir.exists()
    assert (current_dir / "unknown" / "payload.bin").read_bytes() == b"filesystem migration payload\x00\xff"


def test_snapshot_uses_declared_filesystem(snapshot: Snapshot):
    from django.db.models import CharField
    from django_filesystem_migrations.models import ModelWithFilesystem

    assert isinstance(snapshot, ModelWithFilesystem)
    assert Snapshot.filesystem.current == snapshot.fs_version == "0.9.5"
    field = Snapshot._meta.get_field("fs_version")
    assert isinstance(field, CharField)
    assert field.get_default() == Snapshot.filesystem.current
    assert not snapshot.fs_migration_needed
    assert snapshot.get_storage_path_for_version() == snapshot.output_dir


def test_fs_version_has_database_index():
    assert getattr(Snapshot._meta.get_field("fs_version"), "db_index") is True
    constraints = connection.introspection.get_constraints(connection.cursor(), Snapshot._meta.db_table)
    assert any(index["index"] and index["columns"] == ["fs_version"] for index in constraints.values())


def test_resume_refuses_to_overwrite_changed_legacy_output(snapshot, monkeypatch):
    legacy_dir, current_dir = _make_legacy_snapshot(snapshot)
    monkeypatch.setattr(Snapshot, "_cleanup_old_migration_dir", lambda *_args: True)
    snapshot.migrate_filesystem_to_current_version()
    (legacy_dir / "unknown" / "payload.bin").write_bytes(b"changed after database commit")

    with pytest.raises(SnapshotMigrationError, match="overwrite a different output"):
        snapshot.migrate_filesystem_to_current_version()

    assert legacy_dir.exists()
    assert (current_dir / "unknown" / "payload.bin").read_bytes() == b"filesystem migration payload\x00\xff"


def _hyphenated(path: Path) -> Path:
    import uuid

    return path.with_name(str(uuid.UUID(hex=path.name)))


def test_filesystem_migration_links_hyphenated_crawl_dir(snapshot):
    """Expose the canonical crawl name without relocating historical output."""
    crawl_dir = Path(snapshot.crawl.output_dir)
    legacy_crawl_dir = _hyphenated(crawl_dir)
    legacy_crawl_dir.mkdir(parents=True)
    (legacy_crawl_dir / "sources.txt").write_text("https://example.com\n", encoding="utf-8")
    Snapshot.objects.filter(pk=snapshot.pk).update(fs_version="0.9.0")
    snapshot.refresh_from_db()

    snapshot.migrate_filesystem_to_current_version()
    snapshot.refresh_from_db()

    assert snapshot.fs_version == snapshot.filesystem.current
    assert legacy_crawl_dir.is_dir() and crawl_dir.is_symlink()
    assert (crawl_dir / "sources.txt").read_text(encoding="utf-8") == "https://example.com\n"


def _store_previous_layout_in_hyphenated_dirs(snapshot) -> tuple[Path, Path, Path, Path]:
    """Recreate rows that 0.9.4-era imports left in hyphenated folders."""
    Snapshot.objects.filter(pk=snapshot.pk).update(
        status=Snapshot.StatusChoices.SEALED,
        retry_at=None,
        fs_version=PREVIOUS_FS_VERSION,
        config={"PERMISSIONS": "public"},
    )
    snapshot.refresh_from_db()
    assert snapshot.fs_migration_needed
    current_dir = snapshot.get_storage_path_for_version()
    crawl_dir = Path(snapshot.crawl.output_dir)
    legacy_dir, legacy_crawl_dir = _hyphenated(current_dir), _hyphenated(crawl_dir)
    (legacy_dir / "wget").mkdir(parents=True)
    (legacy_dir / "wget" / "index.html").write_text("<html>saved hyphenated capture</html>", encoding="utf-8")
    legacy_crawl_dir.mkdir(parents=True)
    (legacy_crawl_dir / "sources.txt").write_text("https://example.com\n", encoding="utf-8")
    assert not current_dir.exists() and not crawl_dir.exists()
    return current_dir, crawl_dir, legacy_dir, legacy_crawl_dir


# 0.9.4-era imports stored some rows in hyphenated folders; the next layout
# version moves them, so this is the version every existing row starts from.
PREVIOUS_FS_VERSION = "0.9.4"


def test_rescan_moves_hyphenated_previous_layout_dirs_into_db_paths(snapshot):
    """`update --rescan` makes disk match what request handlers read from the DB."""
    from archivebox.cli.archivebox_update import process_all_db_snapshots
    from archivebox.core.rescan import rescan_snapshots

    current_dir, crawl_dir, legacy_dir, legacy_crawl_dir = _store_previous_layout_in_hyphenated_dirs(snapshot)

    # The two phases `update --rescan --migrate-only` runs.
    stats = rescan_snapshots()
    process_all_db_snapshots(migrate=True)

    snapshot.refresh_from_db()
    assert stats["Errors"] == 0
    assert snapshot.fs_version == snapshot.filesystem.current
    assert not legacy_dir.exists()
    assert legacy_crawl_dir.is_dir() and crawl_dir.is_symlink()
    assert (current_dir / "wget" / "index.html").read_text(encoding="utf-8") == "<html>saved hyphenated capture</html>"
    assert (current_dir / CONSTANTS.JSONL_INDEX_FILENAME).is_file()
    assert (crawl_dir / "sources.txt").read_text(encoding="utf-8") == "https://example.com\n"
    crawl_link = crawl_dir / "snapshots" / Snapshot.extract_domain_from_url(snapshot.url) / str(snapshot.id)
    assert crawl_link.resolve() == current_dir.resolve()


def test_hyphenated_previous_layout_serves_until_lazy_migration_moves_it(snapshot, client, admin_user):
    """Nobody has to run `update --rescan`: the fallback serves the old folder and
    the existing scheduled maintenance migrates it to the canonical path."""
    from archivebox.cli.archivebox_update import run_scheduled_maintenance
    from archivebox.core.routes_util import get_snapshot_host
    from archivebox.workers.runner import run_pending_crawls
    from archivebox.tests.conftest import WEB_TEST_HOST
    from archivebox.tests.test_search import consume_streaming_response

    current_dir, crawl_dir, legacy_dir, legacy_crawl_dir = _store_previous_layout_in_hyphenated_dirs(snapshot)
    client.force_login(admin_user)

    def assert_served_file():
        from lxml.html import fromstring

        host = get_snapshot_host(str(snapshot.id))
        rendered = client.get("/wget/index.html", HTTP_HOST=host)
        assert rendered.status_code == 200
        body = consume_streaming_response(rendered) if rendered.streaming else rendered.content
        document = fromstring(body)
        assert document.xpath("normalize-space(string(//body))") == "saved hyphenated capture"
        assert document.xpath("//link[@rel='canonical']/@href") == [snapshot.url]
        assert document.xpath("//meta[@name='robots']/@content") == ["noindex, follow"]

        raw = client.get("/wget/index.html?raw=1", HTTP_HOST=host)
        assert raw.status_code == 200
        raw_body = consume_streaming_response(raw) if raw.streaming else raw.content
        assert raw_body == b"<html>saved hyphenated capture</html>"

    detail = client.get(f"/{snapshot.archive_path_from_db}", HTTP_HOST=WEB_TEST_HOST, follow=True)
    assert detail.status_code == 200
    assert snapshot.url in detail.content.decode()
    assert_served_file()

    run_scheduled_maintenance()
    run_pending_crawls(maintenance_only=True)

    snapshot.refresh_from_db()
    assert snapshot.fs_version == snapshot.filesystem.current
    assert Path(snapshot.output_dir) == current_dir
    assert not legacy_dir.exists()
    assert legacy_crawl_dir.is_dir() and crawl_dir.is_symlink()
    assert (current_dir / "wget" / "index.html").read_text(encoding="utf-8") == "<html>saved hyphenated capture</html>"
    assert (crawl_dir / "sources.txt").read_text(encoding="utf-8") == "https://example.com\n"
    crawl_link = crawl_dir / "snapshots" / Snapshot.extract_domain_from_url(snapshot.url) / str(snapshot.id)
    assert crawl_link.resolve() == current_dir.resolve()
    assert_served_file()


def test_previous_layout_migration_is_one_existence_check_per_snapshot_without_walks(snapshot):
    """Every existing row takes this step, usually on remote storage: when the
    folder is already canonical it must cost one stat (plus the crawl's), no walk."""
    from archivebox.tests.test_archive_storage_isolation import observe_archive_access

    Snapshot.objects.filter(pk=snapshot.pk).update(fs_version=PREVIOUS_FS_VERSION)
    snapshot.refresh_from_db()
    current_dir = snapshot.get_storage_path_for_version()
    (current_dir / "wget").mkdir(parents=True)
    (current_dir / "wget" / "index.html").write_text("<html>canonical</html>", encoding="utf-8")
    snapshot.crawl.output_dir.mkdir(parents=True, exist_ok=True)

    with observe_archive_access(CONSTANTS.ARCHIVE_DIR) as touches:
        snapshot.migrate_filesystem_to_current_version()

    snapshot.refresh_from_db()
    assert snapshot.fs_version == snapshot.filesystem.current
    assert [touch.split("(", 1)[0] for touch in touches] == ["stat", "stat"], "\n".join(touches)
    assert _hyphenated(current_dir).name in touches[0] and _hyphenated(Path(snapshot.crawl.output_dir)).name in touches[1]


def test_filesystem_migration_can_reverse_a_directory_rename(snapshot):
    from django.db.migrations.exceptions import IrreversibleError
    from django_filesystem_migrations import Filesystem, Migration

    current = snapshot.filesystem.current
    canonical = snapshot.get_storage_path_for_version(current)
    legacy = _hyphenated(canonical)
    canonical.mkdir(parents=True, exist_ok=True)
    snapshot.write_index_jsonl()
    manifest = CONSTANTS.JSONL_INDEX_FILENAME
    contents = (canonical / manifest).read_bytes()

    def path(row, version):
        directory = row.get_storage_path_for_version(current)
        return directory if version == current else _hyphenated(directory)

    def rename(row, source, destination):
        assert not connection.in_atomic_block
        assert source == path(row, row.fs_version)
        source.rename(destination)

    # A pure rename is reversible. ArchiveBox's actual conversion can merge
    # two directories, so its reverse must fail before touching either path.
    with pytest.raises(IrreversibleError):
        Snapshot.filesystem.migrate(snapshot, target=PREVIOUS_FS_VERSION)
    layout = Filesystem(path=path, migrations=[Migration(PREVIOUS_FS_VERSION, current, rename, backwards=rename)])
    layout.migrate(snapshot, target=PREVIOUS_FS_VERSION)
    snapshot.refresh_from_db()
    assert snapshot.fs_version == PREVIOUS_FS_VERSION
    assert (legacy / manifest).read_bytes() == contents
    assert not canonical.exists()
    layout.migrate(snapshot)
    snapshot.refresh_from_db()
    assert snapshot.fs_version == current
    assert (canonical / manifest).read_bytes() == contents
    assert not legacy.exists()
