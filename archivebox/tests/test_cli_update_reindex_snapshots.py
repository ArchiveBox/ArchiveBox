import json
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from archivebox.tests.conftest import cli_env, run_archivebox_cmd

import pytest
from django.utils import timezone

from archivebox.core.models import ArchiveResult, Snapshot
from archivebox.tests.migrations_helpers import filesystem_manifest
from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


def test_rescan_preserves_legacy_snapshot_and_result_identities(initialized_archive):
    env = cli_env(disable_extractors=True)
    snapshot_id, result_id = uuid.uuid4(), uuid.uuid4()
    legacy_dir = initialized_archive / "archive" / "1615190176"
    legacy_dir.mkdir()
    payload = b"<html>Preserve this saved capture</html>"
    (legacy_dir / "singlefile.html").write_bytes(payload)
    metadata = {
        "id": str(snapshot_id),
        "url": "https://example.com/legacy-identity",
        "timestamp": legacy_dir.name,
        "title": "Original capture",
        "created_at": "2021-03-08T07:56:16+00:00",
        "modified_at": "2021-03-08T07:58:16+00:00",
        "downloaded_at": "2021-03-08T07:57:16+00:00",
        "archive_results": [
            {
                "id": str(result_id),
                "plugin": "singlefile",
                "status": "succeeded",
                "output": "singlefile.html",
                "created_at": "2021-03-08T07:56:16+00:00",
                "modified_at": "2021-03-08T07:57:16+00:00",
                "start_ts": "2021-03-08T07:56:16+00:00",
                "end_ts": "2021-03-08T07:57:16+00:00",
            },
        ],
    }
    original_index = json.dumps(metadata)
    (legacy_dir / "index.json").write_text(original_index)
    for _ in range(2):
        run_archivebox_cmd(["update", "--rescan", "--migrate-only"], env=env, check=True)
        with use_archivebox_db(initialized_archive):
            snapshot = Snapshot.objects.get(pk=snapshot_id)
            assert snapshot.timestamp == metadata["timestamp"]
            for name in ("created_at", "modified_at", "downloaded_at"):
                assert getattr(snapshot, name).isoformat() == metadata[name]
            result = snapshot.archiveresult_set.get(pk=result_id)
            for name in ("created_at", "modified_at", "start_ts", "end_ts"):
                assert getattr(result, name).isoformat() == metadata["archive_results"][0][name]
            assert (snapshot.output_dir / "singlefile.html").read_bytes() == payload
            assert (snapshot.output_dir / "index.json").read_text() == original_index


@pytest.mark.parametrize("collision", ["id", "timestamp", "same_url_timestamp"])
def test_rescan_rejects_conflicting_legacy_identity(initialized_archive, collision):
    env = cli_env(disable_extractors=True)
    run_archivebox_cmd(["snapshot", "create", "https://example.com/destination"], env=env, check=True)
    with use_archivebox_db(initialized_archive):
        existing = Snapshot.objects.get()
        original = (existing.pk, existing.url, existing.timestamp, existing.created_at, existing.modified_at)
    timestamp = "1615190176" if collision == "id" else existing.timestamp
    legacy_dir = initialized_archive / "archive" / timestamp
    legacy_dir.mkdir()
    metadata = {
        "id": str(existing.pk if collision == "id" else uuid.uuid4()),
        "url": existing.url if collision == "same_url_timestamp" else "https://example.com/source",
        "timestamp": timestamp,
    }
    original_index = json.dumps(metadata)
    (legacy_dir / "index.json").write_text(original_index)
    result = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], env=env)
    assert result.returncode == 1, result.stdout + result.stderr
    with use_archivebox_db(initialized_archive):
        assert Snapshot.objects.count() == 1
        existing.refresh_from_db()
        assert (existing.pk, existing.url, existing.timestamp, existing.created_at, existing.modified_at) == original
    assert (legacy_dir / "index.json").read_text() == original_index


@pytest.mark.parametrize("index_format", ["history", "archive_results"])
def test_rescan_imports_legacy_result_rows_and_saved_content(tmp_path, initialized_archive, index_format):
    """Issue #1899: orphan metadata must become visible results on the first import."""
    env = cli_env(disable_extractors=True)
    legacy_dir = tmp_path / "archive" / "1615190176"
    legacy_dir.mkdir(parents=True)
    payload = b"<html><title>Recovered capture</title><body>saved content</body></html>"
    (legacy_dir / "singlefile.html").write_bytes(payload)
    entry = {
        "plugin": "singlefile",
        "status": "succeeded",
        "output": "singlefile.html",
        "start_ts": "2021-03-07T23:56:16-08:00",
        "end_ts": "2021-03-07T23:56:16-08:00",
    }
    metadata = {
        "url": "https://example.com/recovered",
        "timestamp": legacy_dir.name,
        "title": "Recovered capture",
        "tags": " portable , review, portable ",
        index_format: {"singlefile": [entry]} if index_format == "history" else [entry],
    }
    original_json = json.dumps(metadata)
    (legacy_dir / "index.json").write_text(original_json)
    result_id = None
    for _ in range(2):
        command = run_archivebox_cmd(["update", "--rescan", "--migrate-only"], env=env, timeout=60)
        assert command.returncode == 0, command.stdout + command.stderr
        with use_archivebox_db(tmp_path):
            snapshot = Snapshot.objects.get(url=metadata["url"])
            result = snapshot.archiveresult_set.get(plugin="singlefile")
            assert result.status == "succeeded"
            assert result.output_size == len(payload)
            assert result.output_files
            assert snapshot.status == "sealed"
            assert set(snapshot.tags.values_list("name", flat=True)) == {"portable", "review"}
            assert snapshot.archiveresult_set.count() == 1
            assert snapshot.output_size == len(payload)
            assert (snapshot.output_dir / "singlefile.html").read_bytes() == payload
            assert (snapshot.output_dir / "index.json").read_text() == original_json
            if result_id is not None:
                assert result.pk == result_id
            result_id = result.pk


def test_update_imports_orphaned_snapshots(tmp_path, initialized_archive):
    """Test that archivebox update imports real legacy archive directories."""
    env = cli_env(disable_extractors=True)
    legacy_timestamp = "1710000000"
    legacy_dir = tmp_path / "archive" / legacy_timestamp
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "singlefile.html").write_text("<html>example</html>")
    (legacy_dir / "index.jsonl").write_text('{"type":"Process","id":"incomplete"}\n')
    (legacy_dir / "index.json").write_text(
        json.dumps(
            {
                "url": "https://example.com",
                "timestamp": legacy_timestamp,
                "title": "Example Domain",
                "fs_version": "0.8.0",
                "archive_results": [],
            },
        ),
    )

    # Filesystem-only discovery is explicit; default update stays lazy.
    update_process = run_archivebox_cmd(
        ["update", "--rescan", "--migrate-only"],
        env=env,
        timeout=60,
    )
    assert update_process.returncode == 0, update_process.stderr

    with use_archivebox_db(tmp_path):
        migrated_snapshot = Snapshot.objects.get()
        row = (migrated_snapshot.url, migrated_snapshot.fs_version)
        migrated_dir = Path(migrated_snapshot.output_dir)

    assert row == ("https://example.com", Snapshot._fs_current_version())
    assert not legacy_dir.exists()
    assert migrated_dir.exists()
    assert '{"type":"Process","id":"incomplete"}\n' in (migrated_dir / "index.jsonl").read_text()
    assert (migrated_dir / "singlefile.html").exists()


@pytest.mark.parametrize("source_version", tuple(Snapshot._FS_VERSION_MIGRATION_PATHS))
def test_update_migrates_every_declared_filesystem_version(tmp_path, initialized_archive, source_version):
    """Every declared hop must complete through the public maintenance command."""
    env = cli_env(disable_extractors=True)
    url = f"https://example.com/fs-{source_version}"
    legacy_layout = source_version.startswith(("0.7.", "0.8."))
    add_process = run_archivebox_cmd(["add", url], env=env, timeout=90)
    assert add_process.returncode == 0, add_process.stderr
    with use_archivebox_db(tmp_path):
        snapshot = Snapshot.objects.get(url=url)
        destination = snapshot.output_dir
        Snapshot.objects.filter(pk=snapshot.pk).update(
            fs_version=source_version,
            status=Snapshot.StatusChoices.QUEUED,
            retry_at=None,
        )
        snapshot.refresh_from_db()
        source_dir = tmp_path / "archive" / snapshot.timestamp if legacy_layout else destination
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="singlefile",
            hook_name="on_Snapshot__singlefile",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
        )

    if legacy_layout:
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "index.jsonl").unlink(missing_ok=True)
        (source_dir / "index.json").write_text(
            json.dumps(
                {
                    "url": url,
                    "timestamp": snapshot.timestamp,
                    "title": f"Filesystem {source_version}",
                    "fs_version": source_version,
                    "status": "queued",
                    "archive_results": [],
                },
            ),
        )
    if legacy_layout:
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "existing-user-output.bin").write_bytes(b"preserve interrupted migration output")

    (source_dir / "unknown" / "empty").mkdir(parents=True, exist_ok=True)
    (source_dir / "unknown" / "payload.bin").write_bytes(b"filesystem migration payload\x00\xff")
    (source_dir / "unknown" / "payload-link").symlink_to("payload.bin")
    (source_dir / "singlefile").mkdir(exist_ok=True)
    (source_dir / "singlefile" / "singlefile.html").write_text("<html>preserved output</html>")
    original_tree = filesystem_manifest(source_dir)
    original_tree.pop("index.jsonl", None)

    update_process = run_archivebox_cmd(["update", "--migrate-only"], env=env, timeout=90)
    assert update_process.returncode == 0, f"Initial update failed: {update_process.stderr}"

    with use_archivebox_db(tmp_path):
        snapshot = Snapshot.objects.get(url=url)
        assert snapshot.fs_version == Snapshot._fs_current_version()
        migrated_dir = snapshot.output_dir.resolve()
        migrated_tree = filesystem_manifest(migrated_dir)
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert snapshot.retry_at is not None
        result.refresh_from_db()
        # Migration projects filesystem facts without changing result lifecycle.
        assert "singlefile.html" in result.output_files
        assert result.output_size > 0
        if legacy_layout:
            assert (migrated_dir / "existing-user-output.bin").read_bytes() == b"preserve interrupted migration output"

    assert {path: migrated_tree.get(path) for path in original_tree} == original_tree
    if legacy_layout:
        assert not source_dir.exists()

    update_process = run_archivebox_cmd(["update", "--migrate-only"], env=env, timeout=90)
    assert update_process.returncode == 0, f"Idempotency update failed: {update_process.stderr}"
    with use_archivebox_db(tmp_path):
        snapshot.refresh_from_db()
        assert snapshot.fs_version == Snapshot._fs_current_version()
        assert snapshot.retry_at is not None
        assert filesystem_manifest(snapshot.output_dir.resolve()) == migrated_tree


@pytest.mark.django_db(transaction=True)
def test_reindex_snapshots_runs_only_missing_sealed_search_indexes():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.cli.archivebox_update import reindex_snapshots
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com\nhttps://example.org",
        created_by_id=get_or_create_system_user_pk(),
        status=Crawl.StatusChoices.SEALED,
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    paused_snapshot = Snapshot.objects.create(
        url="https://example.com/paused",
        crawl=crawl,
        status=Snapshot.StatusChoices.PAUSED,
    )
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="search_backend_sqlite",
        hook_name="on_Snapshot__90_index_sqlite",
        status=ArchiveResult.StatusChoices.SUCCEEDED,
        output_str="old index hit",
        output_json={"indexed": True},
        output_files={"search.sqlite3": {"size": 123}},
        output_size=123,
    )
    output_dir = snapshot.output_dir
    (output_dir / "title").mkdir(parents=True, exist_ok=True)
    (output_dir / "title" / "title.txt").write_text("Example Domain")
    (output_dir / "dom").mkdir(parents=True, exist_ok=True)
    (output_dir / "dom" / "output.html").write_text("<html><body>Example searchable text</body></html>")
    missing_snapshot = Snapshot.objects.create(
        url="https://example.org",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    original_downloaded_at = missing_snapshot.downloaded_at
    missing_output_dir = missing_snapshot.output_dir
    (missing_output_dir / "title").mkdir(parents=True, exist_ok=True)
    (missing_output_dir / "title" / "title.txt").write_text("Missing Search Index")

    original_engine = os.environ.get("SEARCH_BACKEND_ENGINE")
    os.environ["SEARCH_BACKEND_ENGINE"] = "sqlite"
    try:
        stats = reindex_snapshots(
            Snapshot.objects.filter(id__in=(snapshot.id, missing_snapshot.id, paused_snapshot.id)).select_related("crawl"),
            search_plugins=["search_backend_sqlite"],
            batch_size=10,
        )
    finally:
        if original_engine is None:
            os.environ.pop("SEARCH_BACKEND_ENGINE", None)
        else:
            os.environ["SEARCH_BACKEND_ENGINE"] = original_engine

    result.refresh_from_db()

    snapshot.refresh_from_db()
    missing_snapshot.refresh_from_db()
    assert stats["processed"] == 1
    assert stats["requested"] == 1
    assert stats["queued"] == 0
    assert stats["reindexed"] == 1
    assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
    assert result.output_str == "old index hit"
    assert result.output_json == {"indexed": True}
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert missing_snapshot.status == Snapshot.StatusChoices.SEALED
    assert missing_snapshot.downloaded_at == original_downloaded_at
    crawl.refresh_from_db()
    assert crawl.status == Crawl.StatusChoices.SEALED
    assert missing_snapshot.archiveresult_set.filter(
        plugin="search_backend_sqlite",
        status__in=[ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS],
    ).exists()
    assert not paused_snapshot.archiveresult_set.exists()


@pytest.mark.django_db(transaction=True)
def test_update_schedule_backfills_missing_search_index_without_reopening_snapshot(initialized_archive):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl, CrawlSchedule
    from archivebox.tests.conftest import _set_archivebox_config

    # Search backends are Machine settings, independent of crawl plugin selection.
    # Configure SQLite alone so this test cannot depend on an ambient Sonic daemon.
    _set_archivebox_config(
        initialized_archive,
        "PLUGINS=search_backend_sqlite",
        "SEARCH_BACKEND_ENGINE=sqlite",
        "SEARCH_BACKEND_SQLITE_ENABLED=True",
        "SEARCH_BACKEND_SONIC_ENABLED=False",
    )

    user_id = get_or_create_system_user_pk()
    template = Crawl.objects.create(
        urls="",
        created_by_id=user_id,
        status=Crawl.StatusChoices.SEALED,
    )
    schedule = CrawlSchedule.objects.create(
        template=template,
        schedule="daily",
        config={"SCHEDULE_KIND": "update"},
        created_by_id=user_id,
    )
    crawl = Crawl.objects.create(
        urls="https://example.com/scheduled-search",
        created_by_id=user_id,
        status=Crawl.StatusChoices.SEALED,
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com/scheduled-search",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        fs_version=Snapshot._fs_current_version(),
    )
    stale_snapshot = Snapshot.objects.create(
        url="https://example.com/stale-scheduled-search",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
        fs_version=next(iter(Snapshot._FS_VERSION_MIGRATION_PATHS)),
        retry_at=None,
    )
    (snapshot.output_dir / "title").mkdir(parents=True, exist_ok=True)
    (snapshot.output_dir / "title" / "title.txt").write_text("Scheduled Search Index")

    assert schedule.dispatch() is None
    first_modified_at = schedule.modified_at
    assert schedule.dispatch() is None

    snapshot.refresh_from_db()
    stale_snapshot.refresh_from_db()
    assert snapshot.status == Snapshot.StatusChoices.SEALED
    assert (
        ArchiveResult.objects.filter(
            snapshot=snapshot,
            plugin="search_backend_sqlite",
            status__in=[ArchiveResult.StatusChoices.SUCCEEDED, ArchiveResult.StatusChoices.NORESULTS],
        ).count()
        == 1
    )
    assert not ArchiveResult.objects.filter(snapshot=snapshot, status=ArchiveResult.StatusChoices.QUEUED).exists()
    assert set(snapshot.archiveresult_set.values_list("plugin", flat=True)) == {"search_backend_sqlite"}
    assert stale_snapshot.retry_at is not None
    assert not ArchiveResult.objects.filter(snapshot=stale_snapshot, plugin="search_backend_sqlite").exists()
    assert schedule.modified_at >= first_modified_at


@pytest.mark.django_db
def test_build_filtered_snapshots_queryset_respects_resume_cutoff():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.cli.archivebox_update import _build_filtered_snapshots_queryset
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com\nhttps://example.org\nhttps://example.net",
        created_by_id=get_or_create_system_user_pk(),
    )
    base = timezone.make_aware(datetime(2026, 3, 23, 12, 0, 0))
    older = Snapshot.objects.create(
        url="https://example.net",
        crawl=crawl,
        bookmarked_at=base - timedelta(hours=2),
    )
    middle = Snapshot.objects.create(
        url="https://example.org",
        crawl=crawl,
        bookmarked_at=base - timedelta(hours=1),
    )
    newer = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        bookmarked_at=base,
    )

    snapshots = list(
        _build_filtered_snapshots_queryset(
            filter_patterns=(),
            filter_type="exact",
            before=None,
            after=None,
            resume=middle.timestamp,
        ).values_list("id", flat=True),
    )

    assert str(newer.id) not in {str(snapshot_id) for snapshot_id in snapshots}
    assert set(map(str, snapshots)) == {str(middle.id), str(older.id)}


@pytest.mark.django_db
def test_build_filtered_snapshots_queryset_accepts_list_style_filters():
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.cli.archivebox_update import _build_filtered_snapshots_queryset
    from archivebox.core.models import Snapshot, Tag
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com\nhttps://example.org",
        created_by_id=get_or_create_system_user_pk(),
    )
    tagged = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        title="Example Domain",
        status=Snapshot.StatusChoices.SEALED,
    )
    Snapshot.objects.create(
        url="https://example.org",
        crawl=crawl,
        title="Other Example",
        status=Snapshot.StatusChoices.QUEUED,
    )
    tagged.tags.add(Tag.objects.create(name="keep"))

    snapshots = list(
        _build_filtered_snapshots_queryset(
            filter_patterns=(),
            filter_type="exact",
            status=Snapshot.StatusChoices.SEALED,
            url__icontains="example",
            tag="keep",
            crawl_id=str(crawl.id),
            limit=1,
            sort="url",
        ).values_list("id", flat=True),
    )

    assert snapshots == [tagged.id]


@pytest.mark.django_db
def test_reconcile_with_index_json_tolerates_null_title(tmp_path):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        title="Example Domain",
        status=Snapshot.StatusChoices.SEALED,
    )
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.json").write_text(
        json.dumps(
            {
                "url": snapshot.url,
                "timestamp": snapshot.timestamp,
                "title": None,
                "archive_results": [],
            },
        ),
    )

    snapshot.reconcile_with_index_json()
    snapshot.refresh_from_db()

    assert snapshot.title == "Example Domain"


@pytest.mark.django_db
@pytest.mark.parametrize("legacy_cmd", [None, 'fetch_page_title("https://example.com/a path")'])
def test_reconcile_with_index_json_imports_legacy_archive_results_and_process(tmp_path, legacy_cmd):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.json").write_text(
        json.dumps(
            {
                "url": snapshot.url,
                "timestamp": snapshot.timestamp,
                "title": "Example Domain",
                "archive_results": [
                    {
                        "plugin": "screenshot",
                        "status": "succeeded",
                        "output": "screenshot.png",
                        "output_files": {"screenshot.png": {"size": 3}},
                        "output_size": 3,
                        "start_ts": "2024-01-01T00:00:00+00:00",
                        "end_ts": "2024-01-01T00:00:01+00:00",
                        "cmd": legacy_cmd if legacy_cmd is not None else ["screenshot", snapshot.url],
                        "pwd": str(output_dir / "screenshot"),
                    },
                ],
            },
        ),
    )

    snapshot.reconcile_with_index_json()

    result = ArchiveResult.objects.get(snapshot=snapshot, plugin="screenshot")
    assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
    assert result.output_str == "screenshot.png"
    assert result.output_files == {"screenshot.png": {"extension": "png", "mimetype": "image/png", "size": 3}}
    assert result.process is not None
    expected_cmd = [legacy_cmd] if legacy_cmd is not None else ["screenshot", snapshot.url]
    assert result.cmd == expected_cmd
    assert result.process.cmd == expected_cmd
    assert result.pwd == str(output_dir / "screenshot")
    assert (output_dir / "index.json").exists()
    jsonl_text = (output_dir / "index.jsonl").read_text()
    assert '"type": "ArchiveResult"' in jsonl_text
    assert '"type": "Process"' in jsonl_text


@pytest.mark.django_db
def test_reconcile_with_index_json_merges_retried_archive_results(tmp_path):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com",
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "index.json").write_text(
        json.dumps(
            {
                "url": snapshot.url,
                "timestamp": snapshot.timestamp,
                "title": "Example Domain",
                "archive_results": [
                    {
                        "plugin": "dom",
                        "hook_name": "on_Snapshot__12_dom.js",
                        "status": "failed",
                        "output": "first attempt failed",
                        "start_ts": "2024-01-01T00:00:00+00:00",
                        "end_ts": "2024-01-01T00:00:01+00:00",
                    },
                    {
                        "plugin": "dom",
                        "hook_name": "on_Snapshot__12_dom.js",
                        "status": "succeeded",
                        "output": "dom/output.html",
                        "output_files": {"output.html": {"size": 42}},
                        "output_size": 42,
                        "start_ts": "2024-01-01T00:01:00+00:00",
                        "end_ts": "2024-01-01T00:01:01+00:00",
                    },
                ],
            },
        ),
    )

    snapshot.reconcile_with_index_json()

    result = ArchiveResult.objects.get(snapshot=snapshot, plugin="dom", hook_name="on_Snapshot__12_dom.js")
    assert ArchiveResult.objects.filter(snapshot=snapshot, plugin="dom", hook_name="on_Snapshot__12_dom.js").count() == 1
    assert result.status == ArchiveResult.StatusChoices.SUCCEEDED
    assert result.output_str == "dom/output.html"
    assert result.output_size == 42


@pytest.mark.django_db
def test_reconcile_with_index_json_trusts_legacy_archive_results(tmp_path):
    from archivebox.base_models.models import get_or_create_system_user_pk
    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(
        urls="https://example.com/page",
        created_by_id=get_or_create_system_user_pk(),
    )
    snapshot = Snapshot.objects.create(
        url="https://example.com/page",
        crawl=crawl,
        status=Snapshot.StatusChoices.SEALED,
    )
    output_dir = snapshot.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "screenshot.png").write_bytes(b"png")
    (output_dir / "output.html").write_text("<html>root wget output</html>")
    (output_dir / "example.com").mkdir()
    (output_dir / "example.com" / "page.html").write_text("<html>mirror output</html>")
    (output_dir / "cdn.example.com").mkdir()
    (output_dir / "cdn.example.com" / "asset.js").write_text("console.log('asset')")
    (output_dir / "index.json").write_text(
        json.dumps(
            {
                "url": snapshot.url,
                "timestamp": snapshot.timestamp,
                "title": "Example Domain",
                "archive_results": [
                    {
                        "plugin": "screenshot",
                        "status": "succeded",
                        "output": "screenshot.png",
                        "start_ts": "2024-01-01T00:00:00+00:00",
                        "end_ts": "2024-01-01T00:00:01+00:00",
                    },
                    {
                        "plugin": "wget",
                        "status": "succeeded",
                        "output": "example.com/page.html",
                        "start_ts": "2024-01-01T00:00:02+00:00",
                        "end_ts": "2024-01-01T00:00:03+00:00",
                    },
                ],
            },
        ),
    )

    snapshot.reconcile_with_index_json()

    results = {result.plugin: result for result in ArchiveResult.objects.filter(snapshot=snapshot)}
    assert set(results) == {"screenshot", "wget"}
    assert results["screenshot"].status == ArchiveResult.StatusChoices.SUCCEEDED
    assert results["screenshot"].output_str == "screenshot.png"
    assert results["screenshot"].output_files == {}
    assert results["wget"].output_str == "example.com/page.html"
    assert results["wget"].output_files == {}


def test_index_only_reports_owned_failure_after_finishing_remaining_batches(initialized_archive, recursive_test_site):
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process

    urls = recursive_test_site["child_urls"]
    blocked_database = initialized_archive / "not-an-index-file"
    blocked_database.mkdir()
    env = cli_env(
        disable_extractors=True,
        PLUGINS="search_backend_sqlite",
        SEARCH_BACKEND_ENGINE="sqlite",
        SEARCH_BACKEND_SQLITE_ENABLED="True",
        SEARCH_BACKEND_SONIC_ENABLED="False",
        SEARCH_BACKEND_SQLITE_DB=blocked_database.name,
    )
    with use_archivebox_db(initialized_archive):
        crawl = Crawl.objects.create(urls="\n".join(urls), status=Crawl.StatusChoices.SEALED)
        historical, empty, failed = (Snapshot.objects.create(crawl=crawl, url=url, status=Snapshot.StatusChoices.SEALED) for url in urls)
        empty.output_dir.mkdir(parents=True, exist_ok=True)
        for snapshot in (historical, failed):
            article = snapshot.output_dir / "readability" / "article.txt"
            article.parent.mkdir(parents=True)
            article.write_text("Stored local fixture text for the real SQLite index hook.")

    # An earlier real command left a failed result. It is not part of the
    # second command's selection or its failure count.
    run_archivebox_cmd(["update", "--index-only", historical.url], cwd=initialized_archive, env=env)
    with use_archivebox_db(initialized_archive):
        old_result = historical.archiveresult_set.get(plugin="search_backend_sqlite")
        assert old_result.status == ArchiveResult.StatusChoices.FAILED
        assert old_result.process.parent.process_type == Process.TypeChoices.UPDATE
        old_process_id = old_result.process_id
        old_parent_id = old_result.process.parent_id

    result = run_archivebox_cmd(
        ["update", "--index-only", "--batch-size=1", failed.url, empty.url],
        cwd=initialized_archive,
        env=env,
    )
    with use_archivebox_db(initialized_archive):
        failed_result = failed.archiveresult_set.get(plugin="search_backend_sqlite")
        empty_result = empty.archiveresult_set.get(plugin="search_backend_sqlite")
        old_result.refresh_from_db()
        assert old_result.status == failed_result.status == ArchiveResult.StatusChoices.FAILED
        assert old_result.process_id == old_process_id
        assert "unable to open database file" in failed_result.process.stderr
        assert empty_result.status == ArchiveResult.StatusChoices.NORESULTS
        assert failed_result.process.started_at < empty_result.process.started_at
        assert failed_result.process.parent_id == empty_result.process.parent_id != old_parent_id
        owner = failed_result.process.parent
        assert owner.process_type == Process.TypeChoices.UPDATE
        assert set(Snapshot.objects.filter(crawl_id=crawl.id).values_list("status", flat=True)) == {Snapshot.StatusChoices.SEALED}

    assert result.returncode == owner.exit_code == 1, result.stdout + result.stderr
    assert "Completed index runs: 1" in result.stdout
    assert "Failed index runs:    1" in result.stdout
