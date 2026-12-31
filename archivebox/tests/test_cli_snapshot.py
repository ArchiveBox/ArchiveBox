"""
Tests for archivebox snapshot CLI command.

Tests cover:
- snapshot create (from URLs, from Crawl JSONL, pass-through)
- snapshot list (with filters)
- snapshot update
- snapshot delete
"""

import json
import os

import pytest

from archivebox.core.models import Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Process
from archivebox.tests import user_manager
from archivebox.tests.conftest import (
    cli_env,
    create_test_url,
    parse_jsonl_output,
    run_archivebox_cmd,
    start_archivebox_server,
    stop_archivebox_process,
    get_free_port,
    wait_for_snapshot_capture,
)
from archivebox.tests.test_orm_helpers import use_archivebox_db

pytestmark = pytest.mark.django_db(transaction=True)


class TestSnapshotCreate:
    """Tests for `archivebox snapshot create`."""

    def test_create_from_url_args(self, initialized_archive):
        """Create snapshot from URL arguments."""
        url = create_test_url()

        result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0, f"Command failed: {result.stderr}"
        assert "Created" in result.stderr

        records = parse_jsonl_output(result.stdout)
        assert len(records) == 1
        assert records[0]["type"] == "Snapshot"
        assert records[0]["url"] == url

    @pytest.mark.parametrize("status", ["queued", "started", "paused", "sealed"])
    @pytest.mark.parametrize("input_type", ["url", "crawl", "snapshot"])
    def test_create_honors_initial_status(self, initialized_archive, status, input_type):
        url = create_test_url()
        args = ["snapshot", "create", "--status", status, "--tag", "research"]
        stdin = None
        if input_type == "url":
            args.append(url)
        elif input_type == "crawl":
            crawl = run_archivebox_cmd(["crawl", "create", url], cwd=initialized_archive, check=True)
            stdin = crawl.stdout
        else:
            stdin = json.dumps({"type": "Snapshot", "url": url})
        result = run_archivebox_cmd(args, stdin=stdin, cwd=initialized_archive, check=True)
        record = next(record for record in parse_jsonl_output(result.stdout) if record["type"] == "Snapshot")
        assert record["status"] == status
        assert "research" in record["tags"]
        with use_archivebox_db(initialized_archive):
            snapshot = Snapshot.objects.get(pk=record["id"])
            assert snapshot.status == status
            if status == "sealed":
                assert snapshot.retry_at is None
            elif status == "paused":
                from archivebox.workers.models import RETRY_AT_MAX

                assert snapshot.retry_at == RETRY_AT_MAX
            else:
                assert snapshot.retry_at is not None
            assert not snapshot.archiveresult_set.exists()

    @pytest.mark.parametrize("lookup", ["id", "url-in-crawl"])
    def test_create_existing_snapshot_uses_lifecycle_status_transitions(self, initialized_archive, lookup):
        url = create_test_url()
        initial = run_archivebox_cmd(["snapshot", "create", url], cwd=initialized_archive, check=True)
        record = parse_jsonl_output(initial.stdout)[0]
        identity = {"type": "Snapshot", "url": url}
        identity["id" if lookup == "id" else "crawl_id"] = record["id" if lookup == "id" else "crawl_id"]
        for status in ("paused", "queued", "sealed", "queued"):
            result = run_archivebox_cmd(
                ["snapshot", "create", "--status", status],
                stdin=json.dumps(identity),
                cwd=initialized_archive,
            )
            assert result.returncode == 0, result.stderr
            updated = parse_jsonl_output(result.stdout)[0]
            assert updated["id"] == record["id"]
            assert updated["status"] == status
            with use_archivebox_db(initialized_archive):
                snapshot = Snapshot.objects.get(pk=record["id"])
                assert snapshot.status == status
                assert Snapshot.objects.filter(url=url).count() == 1
                assert Crawl.objects.count() == 1
                if status == "sealed":
                    assert snapshot.retry_at is None
                elif status == "paused":
                    from archivebox.workers.models import RETRY_AT_MAX

                    assert snapshot.retry_at == RETRY_AT_MAX
                else:
                    assert snapshot.retry_at is not None
                    assert snapshot.crawl.status in snapshot.crawl.RUNNABLE_STATES

    def test_create_rejects_invalid_initial_status(self, initialized_archive):
        url = create_test_url()
        result = run_archivebox_cmd(["snapshot", "create", "--status", "typo", url], cwd=initialized_archive)
        assert result.returncode != 0
        with use_archivebox_db(initialized_archive):
            assert not Snapshot.objects.filter(url=url).exists()

    def test_create_from_crawl_jsonl(self, initialized_archive):
        """Create snapshots from Crawl JSONL input."""
        url = create_test_url()

        # First create a crawl
        _cmd_result = run_archivebox_cmd(["crawl", "create", url], cwd=initialized_archive, default_cli_env=True, disable_extractors=True)
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        crawl = parse_jsonl_output(stdout1)[0]

        # Pipe crawl to snapshot create
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create"],
            stdin=json.dumps(crawl),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout2, stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0, f"Command failed: {stderr}"

        records = parse_jsonl_output(stdout2)
        # Should have the Crawl passed through and the Snapshot created
        types = [r.get("type") for r in records]
        assert "Crawl" in types
        assert "Snapshot" in types

        snapshot = next(r for r in records if r["type"] == "Snapshot")
        assert snapshot["url"] == url

    def test_create_with_tag(self, initialized_archive):
        """New URL and JSONL imports assign their tags to the requesting user."""
        url = "https://news.ycombinator.com/best"
        with use_archivebox_db(initialized_archive):
            owner = user_manager().create_superuser(username="librarian")

        result = run_archivebox_cmd(
            ["snapshot", "create", "--user=librarian", "--tag=test-tag", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert "test-tag" in records[0].get("tags", "")

        # An imported ID identifies the existing snapshot. Adding a second
        # tag must not overwrite the first one or create another row.
        tagged = run_archivebox_cmd(
            ["snapshot", "create", "--user=librarian"],
            stdin=json.dumps({**records[0], "tags": ["Reading List"]}),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert tagged.returncode == 0, tagged.stderr
        updated = parse_jsonl_output(tagged.stdout)[0]
        assert updated["id"] == records[0]["id"]
        assert updated["tags"] == "Reading List,test-tag"
        with use_archivebox_db(initialized_archive):
            assert Snapshot.objects.get(pk=updated["id"]).tags.filter(created_by=owner).count() == 2

    def test_create_passes_through_tag_emitted_by_cli(self, initialized_archive):
        """A real Tag emitted by the CLI remains available to the next stage."""
        tag_result = run_archivebox_cmd(
            ["tag", "create", "snapshot-input-tag"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert tag_result.returncode == 0, tag_result.stderr
        tag_record = parse_jsonl_output(tag_result.stdout)[0]
        url = create_test_url()
        stdin = tag_result.stdout + url + "\n"

        result = run_archivebox_cmd(
            ["snapshot", "create"],
            stdin=stdin,
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)

        assert any(record.get("type") == "Tag" and record["id"] == tag_record["id"] for record in records)
        assert any(record.get("type") == "Snapshot" and record["url"] == url for record in records)

    def test_create_multiple_urls(self, initialized_archive):
        """Create snapshots from multiple URLs."""
        urls = [create_test_url() for _ in range(3)]

        result = run_archivebox_cmd(
            ["snapshot", "create"] + urls,
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert len(records) == 3

        created_urls = {r["url"] for r in records}
        for url in urls:
            assert url in created_urls

    def test_create_keeps_urls_bookmarked_at_the_same_time(self, initialized_archive):
        """Bookmark exports often give several URLs the same date."""
        bookmarked_at = "2024-05-01T00:00:00+00:00"
        urls = [f"https://docs.python.org/3/library/{page}.html" for page in ("json", "csv", "re")]
        crawl = run_archivebox_cmd(["crawl", "create", *urls], cwd=initialized_archive, check=True)
        crawl_id = parse_jsonl_output(crawl.stdout)[0]["id"]
        # The last record arrives in a later command, after the date is taken.
        for batch in (urls[:2], urls[2:]):
            result = run_archivebox_cmd(
                ["snapshot", "create"],
                stdin="\n".join(
                    json.dumps({"type": "Snapshot", "url": url, "crawl_id": crawl_id, "bookmarked_at": bookmarked_at}) for url in batch
                ),
                cwd=initialized_archive,
                default_cli_env=True,
                disable_extractors=True,
            )
            assert result.returncode == 0, result.stderr
            saved = [record for record in parse_jsonl_output(result.stdout) if record.get("type") == "Snapshot"]
            assert [record["url"] for record in saved] == batch, result.stderr

        with use_archivebox_db(initialized_archive):
            snapshots = Snapshot.objects.filter(crawl_id=crawl_id)
            assert {snapshot.url for snapshot in snapshots} == set(urls)
            assert {snapshot.bookmarked_at.isoformat() for snapshot in snapshots} == {bookmarked_at}
            assert len({snapshot.timestamp for snapshot in snapshots}) == 3


class TestSnapshotList:
    """Tests for `archivebox snapshot list`."""

    def test_list_empty(self, initialized_archive):
        """List with no snapshots returns empty."""
        result = run_archivebox_cmd(
            ["snapshot", "list"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        assert "Listed 0 snapshots" in result.stderr

    def test_list_returns_created(self, initialized_archive):
        """List returns previously created snapshots."""
        url = create_test_url()
        run_archivebox_cmd(["snapshot", "create", url], cwd=initialized_archive, default_cli_env=True, disable_extractors=True)

        result = run_archivebox_cmd(
            ["snapshot", "list"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert len(records) >= 1
        assert any(r.get("url") == url for r in records)

    def test_list_filter_by_status(self, initialized_archive):
        """Filter snapshots by status."""
        url = create_test_url()
        run_archivebox_cmd(["snapshot", "create", url], cwd=initialized_archive, default_cli_env=True, disable_extractors=True)

        result = run_archivebox_cmd(
            ["snapshot", "list", "--status=queued"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        for r in records:
            assert r["status"] == "queued"

    def test_list_filter_by_url_contains(self, initialized_archive):
        """Filter snapshots by URL contains."""
        url = create_test_url(domain="unique-domain-12345.com")
        run_archivebox_cmd(["snapshot", "create", url], cwd=initialized_archive, default_cli_env=True, disable_extractors=True)

        result = run_archivebox_cmd(
            ["snapshot", "list", "--url__icontains=unique-domain-12345"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert len(records) == 1
        assert "unique-domain-12345" in records[0]["url"]

    def test_list_with_limit(self, initialized_archive):
        """Limit number of results."""
        for _ in range(3):
            run_archivebox_cmd(
                ["snapshot", "create", create_test_url()],
                cwd=initialized_archive,
                default_cli_env=True,
                disable_extractors=True,
            )

        result = run_archivebox_cmd(
            ["snapshot", "list", "--limit=2"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0
        records = parse_jsonl_output(result.stdout)
        assert len(records) == 2

    def test_list_with_sort_and_limit(self, initialized_archive):
        """Sorting should be applied before limiting."""
        for _ in range(3):
            run_archivebox_cmd(
                ["snapshot", "create", create_test_url()],
                cwd=initialized_archive,
                default_cli_env=True,
                disable_extractors=True,
            )

        result = run_archivebox_cmd(
            ["snapshot", "list", "--limit=2", "--sort=-created_at"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )

        assert result.returncode == 0, f"Command failed: {result.stderr}"
        records = parse_jsonl_output(result.stdout)
        assert len(records) == 2


class TestSnapshotUpdate:
    """Tests for `archivebox snapshot update`."""

    def test_update_status(self, initialized_archive):
        """Update snapshot status."""
        url = create_test_url()
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        snapshot = parse_jsonl_output(stdout1)[0]

        _cmd_result = run_archivebox_cmd(
            ["snapshot", "update", "--status=started"],
            stdin=json.dumps(snapshot),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout2, stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0
        assert "Updated 1 snapshots" in stderr

        records = parse_jsonl_output(stdout2)
        assert records[0]["status"] == "started"

    def test_update_add_tag(self, initialized_archive):
        """Adding a tag preserves existing links and reuses the stored spelling."""
        created = run_archivebox_cmd(
            ["snapshot", "create", "--tag=Hacker News", "https://news.ycombinator.com/newest"],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        assert created.returncode == 0, created.stderr
        snapshot = parse_jsonl_output(created.stdout)[0]

        for tag in ("Reading List", "reading list"):
            result = run_archivebox_cmd(
                ["snapshot", "update", f"--tag={tag}"],
                stdin=json.dumps(snapshot),
                cwd=initialized_archive,
                default_cli_env=True,
                disable_extractors=True,
            )
            assert result.returncode == 0, result.stderr
            assert "Updated 1 snapshots" in result.stderr
            assert parse_jsonl_output(result.stdout)[0]["tags"] == "Hacker News,Reading List"

        with use_archivebox_db(initialized_archive):
            assert Tag.objects.filter(name__iexact="Reading List").count() == 1
            assert Snapshot.objects.get(pk=snapshot["id"]).tags_str() == "Hacker News,Reading List"


class TestSnapshotDelete:
    """Tests for `archivebox snapshot delete`."""

    def test_delete_requires_yes(self, initialized_archive):
        """Delete requires --yes flag."""
        url = create_test_url()
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        snapshot = parse_jsonl_output(stdout1)[0]

        _cmd_result = run_archivebox_cmd(
            ["snapshot", "delete"],
            stdin=json.dumps(snapshot),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        _stdout, stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 1
        assert "--yes" in stderr

    def test_delete_with_yes(self, initialized_archive):
        """Delete with --yes flag works."""
        url = create_test_url()
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        snapshot = parse_jsonl_output(stdout1)[0]

        _cmd_result = run_archivebox_cmd(
            ["snapshot", "delete", "--yes"],
            stdin=json.dumps(snapshot),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        _stdout, stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0
        assert "Deleted 1 snapshots" in stderr

    def test_delete_dry_run(self, initialized_archive):
        """Dry run shows what would be deleted."""
        url = create_test_url()
        _cmd_result = run_archivebox_cmd(
            ["snapshot", "create", url],
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        stdout1, _, _ = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode
        snapshot = parse_jsonl_output(stdout1)[0]

        _cmd_result = run_archivebox_cmd(
            ["snapshot", "delete", "--dry-run"],
            stdin=json.dumps(snapshot),
            cwd=initialized_archive,
            default_cli_env=True,
            disable_extractors=True,
        )
        _stdout, stderr, code = _cmd_result.stdout, _cmd_result.stderr, _cmd_result.returncode

        assert code == 0
        assert "Would delete" in stderr


def test_snapshot_creates_snapshot_with_correct_url(tmp_path, initialized_archive, recursive_test_site):
    """Test that snapshot stores the exact URL in the database."""
    port = get_free_port()
    env = cli_env(port=port, server=True, PLUGINS="wget")
    url = recursive_test_site["root_url"]

    result = run_archivebox_cmd(
        ["snapshot", "create", url],
        cwd=tmp_path,
        env=env,
    )
    assert result.returncode == 0, result.stderr

    with use_archivebox_db(tmp_path):
        snapshot = Snapshot.objects.select_related("crawl__created_by").get(url=url)
        username = snapshot.crawl.created_by.username
        assert snapshot.status == Snapshot.StatusChoices.QUEUED
        assert not snapshot.output_dir.exists()

    inactive_urls = {
        "sealed": recursive_test_site["child_urls"][0],
        "paused": recursive_test_site["child_urls"][1],
    }
    for status, inactive_url in inactive_urls.items():
        created = run_archivebox_cmd(["snapshot", "create", "--status", status, inactive_url], cwd=tmp_path, env=env, check=True)
        assert parse_jsonl_output(created.stdout)[0]["status"] == status

    server = start_archivebox_server(tmp_path, env=env, port=port, log_name="snapshot-create-server.log")
    try:
        assert "Root" in wait_for_snapshot_capture(tmp_path, url, timeout=120)
    finally:
        stop_archivebox_process(server)

    with use_archivebox_db(tmp_path):
        for status, inactive_url in inactive_urls.items():
            inactive = Snapshot.objects.get(url=inactive_url)
            assert inactive.status == status
            assert not inactive.archiveresult_set.exists()
            assert inactive.downloaded_at is None

    # Verify the crawl tree contains a relative symlink to the user-scoped snapshot output.
    snapshots_root = tmp_path / "archive" / "users" / username / "snapshots"
    crawl_root = tmp_path / "archive" / "users" / username / "crawls"
    symlinks = [p for p in crawl_root.rglob("*") if p.is_symlink() and p.resolve().is_dir() and p.resolve().is_relative_to(snapshots_root)]
    assert symlinks, "Snapshot symlink should exist under crawl dir"
    link_path = symlinks[0]

    assert link_path.is_symlink(), "Snapshot symlink should exist under crawl dir"
    link_target = os.readlink(link_path)
    assert not os.path.isabs(link_target), "Symlink should be relative"


def test_snapshot_multiple_urls_creates_multiple_records(tmp_path, initialized_archive):
    """Test that multiple URLs each get their own snapshot record."""
    env = cli_env(disable_extractors=True)

    run_archivebox_cmd(
        [
            "snapshot",
            "create",
            "https://example.com",
            "https://iana.org",
        ],
        cwd=tmp_path,
        env=env,
    )

    with use_archivebox_db(tmp_path):
        urls = list(Snapshot.objects.order_by("url").values_list("url", flat=True))

    assert "https://example.com" in urls
    assert "https://iana.org" in urls
    assert len(urls) >= 2


def test_snapshot_tag_creates_tag_and_links_to_snapshot(tmp_path, initialized_archive):
    """Test that --tag creates tag record and links it to the snapshot."""
    env = cli_env(disable_extractors=True)

    run_archivebox_cmd(
        [
            "snapshot",
            "create",
            "--tag=mytesttag",
            "https://example.com",
        ],
        cwd=tmp_path,
        env=env,
    )

    with use_archivebox_db(tmp_path):
        tag = Tag.objects.filter(name="mytesttag").first()
        assert tag is not None, "Tag 'mytesttag' should exist in core_tag"
        snapshot = Snapshot.objects.filter(url="https://example.com").first()
        assert snapshot is not None
        assert snapshot.tags.filter(pk=tag.pk).exists(), "Tag should be linked to snapshot via core_snapshot_tags"


def test_snapshot_jsonl_output_has_correct_structure(tmp_path, initialized_archive):
    """Test that JSONL output contains required fields with correct types."""
    env = cli_env(disable_extractors=True)

    # Pass URL as argument instead of stdin for more reliable behavior
    result = run_archivebox_cmd(
        ["snapshot", "create", "https://example.com"],
        cwd=tmp_path,
        env=env,
    )

    # Parse JSONL output lines
    records = Process.parse_records_from_text(result.stdout)
    snapshot_records = [r for r in records if r.get("type") == "Snapshot"]

    assert len(snapshot_records) >= 1, "Should output at least one Snapshot JSONL record"

    record = snapshot_records[0]
    assert record.get("type") == "Snapshot"
    assert "id" in record, "Snapshot record should have 'id' field"
    assert "url" in record, "Snapshot record should have 'url' field"
    assert record["url"] == "https://example.com"


def test_snapshot_with_tag_stores_tag_name(tmp_path, initialized_archive):
    """Test that title is stored when provided via tag option."""
    env = cli_env(disable_extractors=True)

    # Use command line args instead of stdin
    run_archivebox_cmd(
        ["snapshot", "create", "--tag=customtag", "https://example.com"],
        cwd=tmp_path,
        env=env,
    )

    with use_archivebox_db(tmp_path):
        tag = Tag.objects.filter(name="customtag").first()

    assert tag is not None
    assert tag.name == "customtag"


def test_snapshot_with_depth_sets_snapshot_depth(tmp_path, initialized_archive):
    """Test that --depth sets snapshot depth when creating snapshots."""
    env = cli_env(disable_extractors=True)

    run_archivebox_cmd(
        [
            "snapshot",
            "create",
            "--depth=1",
            "https://example.com",
        ],
        cwd=tmp_path,
        env=env,
    )

    with use_archivebox_db(tmp_path):
        snapshot = Snapshot.objects.order_by("-created_at").first()

    assert snapshot is not None, "Snapshot should be created when depth is provided"
    assert snapshot.depth == 1, "Snapshot depth should match --depth value"


def test_snapshot_allows_duplicate_urls_across_crawls(tmp_path, initialized_archive):
    """Snapshot create auto-creates a crawl per run; same URL can appear multiple times."""
    env = cli_env(disable_extractors=True)

    # Add same URL twice
    run_archivebox_cmd(
        ["snapshot", "create", "https://example.com"],
        cwd=tmp_path,
        env=env,
    )
    run_archivebox_cmd(
        ["snapshot", "create", "https://example.com"],
        cwd=tmp_path,
        env=env,
    )

    with use_archivebox_db(tmp_path):
        count = Snapshot.objects.filter(url="https://example.com").count()

    assert count == 2, "Same URL should create separate snapshots across different crawls"
