"""
Migration tests from 0.7.x to 0.9.x.

0.7.x schema includes:
- Tag model with ManyToMany to Snapshot
- ArchiveResult model with ForeignKey to Snapshot
- AutoField primary keys
"""

from archivebox.tests import require
import json
import os
import pty
import re
import select
import sqlite3
import termios
import time
import zipfile
from uuid import UUID

import pytest
import requests

from .conftest import cli_env, create_admin_and_token, run_archivebox_cmd, start_archivebox_server, stop_archivebox_process

from .migrations_helpers import (
    SCHEMA_0_7,
    create_data_dir_structure,
    run_archivebox_migration_cmd,
    seed_0_7_data,
    verify_all_snapshots_in_output,
    verify_archiveresult_count,
    verify_foreign_keys,
    verify_snapshot_count,
    verify_snapshot_titles,
    verify_snapshot_urls,
    verify_tag_count,
    verify_preserved_rows,
)


@pytest.fixture
def archive_07(tmp_path):
    """Create a temporary directory with 0.7.x schema and data."""
    db_path = tmp_path / "index.sqlite3"

    # Create directory structure
    create_data_dir_structure(tmp_path)

    # Create database with 0.7.x schema
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_0_7)
    conn.close()

    # Seed with test data
    original_data = seed_0_7_data(db_path)

    return tmp_path, db_path, original_data


def test_migration_progress_in_terminal(archive_07):
    work_dir, db_path, original_data = archive_07
    env = cli_env(disable_extractors=True, SHOW_PROGRESS="True", TERM="xterm-256color")
    for args, label in [
        (["init"], "core.0027"),
        (["update", "--migrate-only", "--limit=2"], "2/2 snapshots"),
        (["update", "--migrate-only", "--resume=0", "--batch-size=20"], "Process.env"),
    ]:
        master, slave = pty.openpty()
        termios.tcsetwinsize(slave, (30, 80))
        output = bytearray()
        process = None
        try:
            process = run_archivebox_cmd(args, cwd=work_dir, env=env, stdout=slave, stderr=slave, wait=False)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    output.extend(os.read(master, 65536))
                elif process.poll() is not None:
                    break
            text = output.decode(errors="replace")
            assert process.poll() == 0, text
            assert "\x1b[2K" in text and label in text, text
            assert text.count("\x1b[?25l") == text.count("\x1b[?25h") > 0
            if args == ["init"]:
                assert re.search(r"\d+/\d+ core\.0027", text), text
                count = len(original_data["archiveresults"])
                assert f"{count}/{count} ArchiveResults" in text, text
                # 0042 uses a plain grouped QuerySet.iterator(). It reads
                # one group per snapshot with no progress calls of its own.
                assert f"core.0042 core_archiveresult {len(original_data['snapshots'])} rows" in text, text
            elif "--limit=2" in args:
                assert "Migrating Process.env" not in text
            else:
                # All processes are scanned, even those with empty or already
                # migrated environments. Their IDs need not be consecutive.
                with sqlite3.connect(db_path) as conn:
                    count = conn.execute("SELECT count(*) FROM machine_process").fetchone()[0]
                assert f"Process.env {count:,}/{count:,} rows" in text, text
                assert "Process.env migrated" not in text
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            os.close(slave)
            os.close(master)
    ok, msg = verify_snapshot_count(db_path, len(original_data["snapshots"]))
    assert ok, msg


def test_migration_preserves_snapshot_count(archive_07):
    """Migration should preserve all snapshots."""
    work_dir, db_path, original_data = archive_07
    expected_count = len(original_data["snapshots"])

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45, env={"SHOW_PROGRESS": "True"})
    assert "\x1b[?25l" not in result.stdout + result.stderr
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_snapshot_count(db_path, expected_count)
    assert ok, msg

    # This collection took the original chain because it already had 0.7
    # migrations. The replacement must not trigger another upgrade on startup.
    checked = run_archivebox_migration_cmd(
        work_dir,
        ["manage", "shell", "-c", "from archivebox.misc.db import migration_state; assert migration_state()[:2] == ([], [])"],
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_legacy_status_derivation_uses_snapshot_index(archive_07):
    work_dir, db_path, original_data = archive_07
    result = run_archivebox_migration_cmd(work_dir, ["manage", "migrate", "core", "0023", "--noinput"])
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(db_path) as db:
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT CASE WHEN EXISTS "
            "(SELECT 1 FROM core_archiveresult WHERE snapshot_id = core_snapshot.id "
            "AND status IN ('queued', 'started', 'backoff')) THEN 'queued' ELSE 'sealed' END FROM core_snapshot",
        ).fetchall()
        assert any("SEARCH core_archiveresult USING" in row[3] for row in plan), plan
        assert db.execute("SELECT COUNT(*) FROM core_archiveresult").fetchone()[0] == len(original_data["archiveresults"])


@pytest.mark.parametrize("applied,target", [("0023", "0022"), ("0024", "0023"), ("0027", "0026"), ("0029", "0028")])
def test_legacy_rebuild_cannot_be_falsely_unapplied(archive_07, applied, target):
    work_dir, db_path, _ = archive_07
    result = run_archivebox_migration_cmd(work_dir, ["manage", "migrate", "core", applied, "--noinput"])
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(db_path) as db:
        before = "\n".join(db.iterdump())
    result = run_archivebox_migration_cmd(work_dir, ["manage", "migrate", "core", target, "--noinput"])
    assert result.returncode != 0
    assert re.search(r"not reversible|cannot reverse", result.stdout + result.stderr)
    with sqlite3.connect(db_path) as db:
        assert "\n".join(db.iterdump()) == before


@pytest.mark.timeout(90)
def test_killed_table_rebuild_preserves_every_row_and_resumes(archive_07):
    import hashlib
    import signal
    from archivebox.tests.conftest import run_archivebox_cmd

    work_dir, db_path, _ = archive_07
    with sqlite3.connect(db_path) as db:
        # Real legacy rows, large enough to interrupt inside the copy instead
        # of relying on a mocked migration or a sleep in production code.
        db.execute("""
            WITH RECURSIVE sequence(n) AS (VALUES(1000) UNION ALL SELECT n+1 FROM sequence WHERE n<100999)
            INSERT INTO core_archiveresult (id, uuid, snapshot_id, extractor, cmd, pwd, cmd_version, output, start_ts, end_ts, status)
            SELECT n, printf('%032x', n), sample.snapshot_id, sample.extractor, sample.cmd, sample.pwd,
                   sample.cmd_version, sample.output, sample.start_ts, sample.end_ts, sample.status
            FROM sequence CROSS JOIN (SELECT * FROM core_archiveresult ORDER BY id LIMIT 1) AS sample
        """)

    def source_digest():
        digest = hashlib.sha256()
        with sqlite3.connect(db_path) as db:
            for row in db.execute("SELECT * FROM core_archiveresult ORDER BY id"):
                digest.update(json.dumps(row).encode())
        return digest.digest()

    original_digest = source_digest()
    process = run_archivebox_cmd(
        ["manage", "migrate", "core", "0023", "--noinput"],
        cwd=work_dir,
        env=cli_env(disable_extractors=True, PYTHONUNBUFFERED="1"),
        wait=False,
    )
    try:
        for line in require(process.stdout):
            if "copied 10000/" in line:
                process.send_signal(signal.SIGKILL)
                break
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == -signal.SIGKILL, stdout + stderr
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGKILL)
            process.wait(timeout=10)
    assert source_digest() == original_digest
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT 1 FROM django_migrations WHERE app='core' AND name LIKE '0023%'").fetchall() == []
        assert db.execute("SELECT name FROM sqlite_master WHERE name='core_archiveresult_new'").fetchall() == []
        source_count = db.execute("SELECT COUNT(*) FROM core_archiveresult").fetchone()[0]

    result = run_archivebox_migration_cmd(work_dir, ["manage", "migrate", "core", "0023", "--noinput"])
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM core_archiveresult").fetchone()[0] == source_count
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_rejects_broken_legacy_references_without_changing_rows_or_history(archive_07):
    work_dir, db_path, _ = archive_07
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE core_archiveresult SET snapshot_id = 'missing' WHERE id = (SELECT MIN(id) FROM core_archiveresult)")
        before_migrations = db.execute("SELECT app, name FROM django_migrations ORDER BY app, name").fetchall()
    result = run_archivebox_migration_cmd(work_dir, ["init"])
    assert result.returncode != 0
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT app, name FROM django_migrations ORDER BY app, name").fetchall() == before_migrations
        assert db.execute("SELECT COUNT(*) FROM core_archiveresult WHERE snapshot_id = 'missing'").fetchone()[0] == 1


def test_migration_preserves_snapshot_urls(archive_07):
    """Migration should preserve all snapshot URLs."""
    work_dir, db_path, original_data = archive_07
    expected_urls = [s["url"] for s in original_data["snapshots"]]

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    up_to_date = run_archivebox_migration_cmd(work_dir, ["init", "--quick"], timeout=45)
    assert up_to_date.returncode == 0, up_to_date.stdout + up_to_date.stderr

    ok, msg = verify_snapshot_urls(db_path, expected_urls)
    assert ok, msg


def test_migration_preserves_snapshot_titles(archive_07):
    """Migration should preserve all snapshot titles."""
    work_dir, db_path, original_data = archive_07
    expected_titles = {s["url"]: s["title"] for s in original_data["snapshots"]}

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_snapshot_titles(db_path, expected_titles)
    assert ok, msg


def test_migration_preserves_tags(archive_07):
    """Migration should preserve all tags."""
    work_dir, db_path, original_data = archive_07
    expected_count = len(original_data["tags"])

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_tag_count(db_path, expected_count + 1)
    assert ok, msg
    with sqlite3.connect(db_path) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM core_tag")}
        assert names == {tag["name"] for tag in original_data["tags"]} | {"depth=1"}


def test_migration_preserves_archiveresults(archive_07):
    """Migration should preserve ArchiveResult rows and link each one to a Process."""
    work_dir, db_path, original_data = archive_07
    expected_count = len(original_data["archiveresults"])
    expected_counts = {}
    for result in original_data["archiveresults"]:
        key = (result["extractor"], result["status"])
        expected_counts[key] = expected_counts.get(key, 0) + 1

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_archiveresult_count(db_path, expected_count)
    assert ok, msg

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT plugin, status, COUNT(*) FROM core_archiveresult GROUP BY plugin, status")
    migrated_counts = {(plugin, status): count for plugin, status, count in cursor.fetchall()}
    cursor.execute("SELECT COUNT(*) FROM core_archiveresult WHERE process_id IS NULL")
    missing_process_count = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM machine_process")
    process_count = cursor.fetchone()[0]
    conn.close()

    assert migrated_counts == expected_counts
    assert missing_process_count == 0
    assert process_count == expected_count


def test_migration_preserves_users_groups_permissions_and_repeated_init(archive_07):
    work_dir, db_path, original_data = archive_07

    for init_number in (1, 2):
        result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=90)
        assert result.returncode == 0, f"Init {init_number} failed: {result.stderr}"
        verify_preserved_rows(db_path, original_data["preserved_rows"])


def test_migration_preserves_duplicate_and_malformed_archiveresult_uuids(archive_07):
    work_dir, db_path, _original_data = archive_07
    duplicate_uuid = "12345678123456781234567812345678"

    with sqlite3.connect(db_path) as conn:
        source_rows = conn.execute(
            "SELECT id, snapshot_id, extractor, status, output FROM core_archiveresult ORDER BY id",
        ).fetchall()
        for row_number, (result_id, *_metadata) in enumerate(source_rows, start=1):
            conn.execute("UPDATE core_archiveresult SET uuid = ? WHERE id = ?", (f"{row_number:032x}", result_id))
        conn.execute(
            "UPDATE core_archiveresult SET uuid = ? WHERE id IN (?, ?)",
            (duplicate_uuid, source_rows[0][0], source_rows[1][0]),
        )
        conn.execute("UPDATE core_archiveresult SET uuid = ? WHERE id = ?", ("not-a-valid-uuid", source_rows[2][0]))

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=90)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    with sqlite3.connect(db_path) as conn:
        migrated_rows = conn.execute(
            "SELECT id, snapshot_id, plugin, status, output_str FROM core_archiveresult ORDER BY snapshot_id, plugin",
        ).fetchall()

    migrated_ids = [row[0] for row in migrated_rows]
    assert len(migrated_rows) == len(source_rows)
    assert len(set(migrated_ids)) == len(source_rows)
    assert all(UUID(result_id).hex == result_id for result_id in migrated_ids)
    assert sorted(row[1:] for row in migrated_rows) == sorted(row[1:] for row in source_rows)


def test_legacy_onedomain_server_upgrade_works_in_auto_mode(archive_07):
    """A 0.7.3 LISTEN_HOST deployment should upgrade without new DNS/TLS config."""
    work_dir, _db_path, original_data = archive_07
    snapshot = original_data["snapshots"][0]
    snapshot_dir = work_dir / "archive" / snapshot["timestamp"]
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    (work_dir / "ArchiveBox.conf").write_text(
        """[SERVER_CONFIG]
LISTEN_HOST = archivebox.mydomain
ALLOWED_HOSTS = archivebox.mydomain,other-intranet-name
CSRF_TRUSTED_ORIGINS = http://admin.archivebox.localhost:5797
PUBLIC_INDEX = True
PUBLIC_SNAPSHOTS = True
PUBLIC_ADD_VIEW = False
""",
        encoding="utf-8",
    )
    (snapshot_dir / "index.json").write_text(
        json.dumps({"url": snapshot["url"], "timestamp": snapshot["timestamp"], "title": snapshot["title"]}),
        encoding="utf-8",
    )
    (snapshot_dir / "output.html").write_text(
        "<!doctype html><script>window.__legacy_dom_ran__ = true;</script>",
        encoding="utf-8",
    )
    (snapshot_dir / "wget").mkdir()
    (snapshot_dir / "wget" / "index.html").write_text(
        "<!doctype html><script>window.__legacy_wget_ran__ = true;</script>",
        encoding="utf-8",
    )
    (snapshot_dir / "singlefile.html").write_text(
        "<!doctype html><script>window.__legacy_singlefile_ran__ = true;</script>",
        encoding="utf-8",
    )
    (snapshot_dir / "screenshot.png").write_bytes(b"\x89PNG\r\n\x1a\nlegacy")
    (snapshot_dir / "output.pdf").write_bytes(b"%PDF-1.4\n%legacy\n")
    (snapshot_dir / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42legacy")
    (snapshot_dir / "gallery.jpg").write_bytes(b"\xff\xd8\xff\xe0legacy\xff\xd9")
    archivewebpage_dir = snapshot_dir / "archivewebpage"
    archivewebpage_dir.mkdir()
    with zipfile.ZipFile(archivewebpage_dir / "archivewebpage.wacz", "w") as wacz:
        wacz.writestr(
            "pages/pages.jsonl",
            '{"format":"json-pages-1.0"}\n{"url":"https://example.com/page1"}\n',
        )

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=60)
    assert result.returncode == 0, f"Init failed: {result.stderr}"
    migrated_config = (work_dir / "ArchiveBox.conf").read_text(encoding="utf-8")
    assert "LISTEN_HOST = archivebox.mydomain" in migrated_config
    assert "ALLOWED_HOSTS = archivebox.mydomain,other-intranet-name" in migrated_config
    assert "BASE_URL = http://archivebox.mydomain" in migrated_config

    script = f"""
from django.contrib.auth import get_user_model
from django.test import Client
from archivebox.config.common import get_config, get_request_config
from archivebox.core.models import Snapshot
from archivebox.core.routes_util import build_admin_url, build_snapshot_url, build_web_url, get_base_url
from archivebox.machine.models import Machine

def body(response):
    return b''.join(response.streaming_content) if response.streaming else response.content

snapshot = Snapshot.objects.get(id='{snapshot["id"]}')
snapshot_id = str(snapshot.id)
config = get_config(resolve_plugins=False)
assert config.SERVER_SECURITY_MODE == 'auto'
assert get_base_url(config=config) == 'http://archivebox.mydomain'
assert Machine.current().config['LISTEN_HOST'] == 'archivebox.mydomain'
assert Machine.current().config['BASE_URL'] == 'http://archivebox.mydomain'

user = get_user_model().objects.get(username='admin')
user.set_password('testpassword')
user.save()
client = Client()

for host in ('archivebox.mydomain', 'other-intranet-name'):
    for app_path in ('/public/', '/admin/login/', '/api/v1/docs'):
        app_response = client.get(app_path, HTTP_HOST=host)
        public_only = host == 'other-intranet-name' and app_path != '/public/'
        assert app_response.status_code == (403 if public_only else 200)
        if public_only:
            assert not app_response.cookies
        assert "script-src 'none'" not in (app_response.headers.get('Content-Security-Policy') or '')

for app_path in ('/public/', '/admin/login/', '/api/v1/docs'):
    assert client.get(app_path, HTTP_HOST='unconfigured-intranet-name').status_code == 400

alternate = client.get('/public/', HTTP_HOST='other-intranet-name')
alternate_config = get_request_config(alternate.wsgi_request)
assert alternate_config.SERVER_SECURITY_MODE == 'safe-onedomain-nojsreplay'
assert build_web_url('/public/', request=alternate.wsgi_request) == 'http://archivebox.mydomain/public/'
assert build_admin_url('/admin/login/', request=alternate.wsgi_request) == 'http://archivebox.mydomain/admin/login/'
assert build_snapshot_url(snapshot_id, 'output.html', request=alternate.wsgi_request).startswith(
    f'http://archivebox.mydomain/snapshot/{{snapshot_id.replace("-", "")}}/'
)

payload = '{{"username":"admin","password":"testpassword"}}'
canonical_post = client.post(
    '/api/v1/auth/get_api_token', data=payload, content_type='application/json', HTTP_HOST='archivebox.mydomain'
)
assert canonical_post.status_code == 200
assert canonical_post.json().get('token')
alternate_post = client.post(
    '/api/v1/auth/get_api_token', data=payload, content_type='application/json', HTTP_HOST='other-intranet-name'
)
assert alternate_post.status_code == 403
client.force_login(user)

for path in ('output.html', 'wget/index.html'):
    response = client.get(f'/snapshot/{{snapshot_id}}/{{path}}', HTTP_HOST='archivebox.mydomain')
    assert response.status_code == 200, (path, response.status_code, response.headers)
    assert response['X-ArchiveBox-Security-Mode'] == 'safe-onedomain-nojsreplay', (path, response.headers)
    assert "script-src 'none'" in response['Content-Security-Policy'], (path, response.headers)

singlefile = client.get(f'/snapshot/{{snapshot_id}}/singlefile.html', HTTP_HOST='archivebox.mydomain')
assert singlefile.status_code == 200
assert 'sandbox;' in singlefile['Content-Security-Policy']
assert "script-src 'none'" in singlefile['Content-Security-Policy']

for path, content_type in (
    ('screenshot.png', 'image/png'),
    ('output.pdf', 'application/pdf'),
    ('video.mp4', 'video/mp4'),
    ('gallery.jpg', 'image/jpeg'),
):
    response = client.get(f'/snapshot/{{snapshot_id}}/{{path}}', HTTP_HOST='archivebox.mydomain')
    assert response.status_code == 200
    assert response['Content-Type'].startswith(content_type)
    assert response['X-Content-Type-Options'] == 'nosniff'
    assert ("script-src 'none'" in response.get('Content-Security-Policy', '')) == (content_type == 'application/pdf')

wacz = client.get(
    f'/snapshot/{{snapshot_id}}/archivewebpage/archivewebpage.wacz?preview=1', HTTP_HOST='archivebox.mydomain'
)
assert wacz.status_code == 200
assert '<replay-web-page' in body(wacz).decode('utf-8', 'ignore')
assert "worker-src 'self'" in wacz['Content-Security-Policy']
assert "script-src 'none'" not in wacz['Content-Security-Policy']

admin = client.get('/admin/login/', HTTP_HOST='archivebox.mydomain')
assert 'Content-Security-Policy' not in admin.headers or "script-src 'none'" not in admin.headers['Content-Security-Policy']
print('OK')
"""
    result = run_archivebox_migration_cmd(work_dir, ["manage", "shell", "-c", script], timeout=60)
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout

    isolated_script = f"""
from django.contrib.auth import get_user_model
from django.test import Client
from archivebox.config.common import get_config
from archivebox.core.models import Snapshot
from archivebox.core.routes_util import get_admin_host, get_api_host, get_snapshot_host

config = get_config(resolve_plugins=False)
assert config.SERVER_SECURITY_MODE == 'safe-subdomains-fullreplay'
assert config.BASE_URL == 'http://archivebox.mydomain'
snapshot = Snapshot.objects.get(id='{snapshot["id"]}')
client = Client()
assert client.get('/admin/login/', HTTP_HOST=get_admin_host(config=config)).status_code == 200
assert client.get('/api/v1/docs', HTTP_HOST=get_api_host(config=config)).status_code == 200
client.force_login(get_user_model().objects.get(username='admin'))
snapshot_response = client.get('/output.html', HTTP_HOST=get_snapshot_host(str(snapshot.id), config=config))
assert snapshot_response.status_code == 200
assert snapshot_response['X-ArchiveBox-Security-Mode'] == 'safe-subdomains-fullreplay'
assert "script-src 'none'" not in (snapshot_response.headers.get('Content-Security-Policy') or '')
print('ISOLATED_OK')
"""
    result = run_archivebox_migration_cmd(
        work_dir,
        ["manage", "shell", "-c", isolated_script],
        timeout=60,
        env={
            "BASE_URL": "http://archivebox.mydomain",
            "SERVER_SECURITY_MODE": "safe-subdomains-fullreplay",
            "ALLOWED_HOSTS": "archivebox.mydomain",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "ISOLATED_OK" in result.stdout


def test_migration_preserves_foreign_keys(archive_07):
    """Migration should maintain foreign key relationships."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_foreign_keys(db_path)
    assert ok, msg


def test_migration_preserves_legacy_timestamp_meanings(archive_07):
    """0.7.x timestamp is bookmark identity; added is row creation; updated is downloaded."""
    work_dir, db_path, original_data = archive_07
    snapshot = original_data["snapshots"][0]
    legacy_bookmark_ts = "1609459200.123456"
    legacy_added = "2024-08-28 09:40:00"
    legacy_updated = "2024-08-29 10:41:00"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE core_snapshot
        SET timestamp = ?, added = ?, updated = ?
        WHERE id = ?
        """,
        (legacy_bookmark_ts, legacy_added, legacy_updated, snapshot["id"]),
    )
    conn.commit()
    conn.close()

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute(
        "SELECT timestamp, bookmarked_at, created_at, modified_at, downloaded_at FROM core_snapshot WHERE id = ?",
        (snapshot["id"],),
    )
    timestamp, bookmarked_at, created_at, modified_at, downloaded_at = cursor.fetchone()
    conn.close()

    assert timestamp == legacy_bookmark_ts
    assert bookmarked_at.startswith("2021-01-01"), bookmarked_at
    assert created_at.startswith("2024-08-28"), created_at
    assert modified_at.startswith("2024-08-29"), modified_at
    assert downloaded_at.startswith("2024-08-29"), downloaded_at


def test_update_saves_migrated_snapshots_without_foreign_key_errors(archive_07):
    """Migrated 0.7.x snapshots should be writable through the current ORM."""
    work_dir, _db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"
    assert "Database schema is current" in result.stdout and "archivebox update --migrate-only" in result.stdout

    # A DB-only restore on a new node has no capture directories yet.
    # Advancing fs_version would hide missing data from the next migration.
    with sqlite3.connect(_db_path) as db:
        historical = db.execute("SELECT id, fs_version FROM core_snapshot WHERE downloaded_at IS NOT NULL ORDER BY id").fetchall()
        assert historical

    result = run_archivebox_migration_cmd(work_dir, ["update", "--migrate-only"], timeout=60)
    output = result.stdout + result.stderr
    assert result.returncode == 0, f"Update failed after migration: {result.stderr}"
    assert "FOREIGN KEY constraint failed" not in output
    assert "Skipping snapshot" not in output
    assert "Queued 0 stale" not in output and "Sealed crawls:" not in output
    assert "Deferred" in output and "archivebox update --migrate-only" in output
    assert "\x1b[" not in output
    with sqlite3.connect(_db_path) as db:
        assert db.execute("SELECT id, fs_version FROM core_snapshot WHERE downloaded_at IS NOT NULL ORDER BY id").fetchall() == historical
    assert not list((work_dir / "archive").rglob("index.jsonl"))


def test_migrated_snapshots_with_timezone_offsets_load_over_http(archive_07, free_tcp_port):
    """Issue #1889: preserved SQLite offsets must not make the snapshot UI return 500."""
    work_dir, db_path, original_data = archive_07
    # Reuse the historical collection fixture, varying only the timestamp storage
    # that triggered the report. Both offsets represent the same UTC instant.
    offsets = ("2025-07-30 08:00:00-04:00", "2025-07-30 17:30:00+05:30")
    for index, snapshot in enumerate(original_data["snapshots"]):
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "UPDATE core_archiveresult SET start_ts = ?, end_ts = ? WHERE snapshot_id = ?",
                (offsets[index % 2], offsets[index % 2], snapshot["id"]),
            )
        output = work_dir / "archive" / snapshot["timestamp"] / "singlefile" / "index.html"
        output.parent.mkdir(parents=True)
        output.write_text(f"<html><body>{snapshot['title']}</body></html>")

    env = cli_env(
        disable_extractors=True,
        BASE_URL=f"http://127.0.0.1:{free_tcp_port}",
        SERVER_SECURITY_MODE="danger-onedomain-fullreplay",
        PERMISSIONS="public",
        PUBLIC_INDEX="True",
    )
    for command in (["init"], ["update", "--migrate-only"]):
        result = run_archivebox_migration_cmd(work_dir, command, env=env, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr

    create_admin_and_token(work_dir)
    server = start_archivebox_server(work_dir, port=free_tcp_port, env=env, log_name="migration-server.log")
    try:
        session = requests.Session()
        login_url = f"http://127.0.0.1:{free_tcp_port}/admin/login/"
        login_page = session.get(login_url, timeout=30)
        csrf = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', login_page.text)
        assert csrf, login_page.text
        login = session.post(
            login_url,
            data={"username": "apitestadmin", "password": "testpass123", "csrfmiddlewaretoken": csrf.group(1), "next": "/admin/"},
            headers={"Referer": login_url},
            allow_redirects=False,
            timeout=30,
        )
        assert login.status_code == 302, login.text
        for snapshot in original_data["snapshots"]:
            url = f"http://127.0.0.1:{free_tcp_port}/snapshot/{snapshot['id']}/index.html"
            response = session.get(url, timeout=30)
            assert response.status_code == 200, response.text
            assert snapshot["title"] in response.text
            assert "downloaded 2025-07-30 12:00" in response.text
            output = session.get(url.removesuffix("index.html") + "singlefile/index.html", timeout=30)
            assert output.status_code == 200, output.text
            assert snapshot["title"] in output.text
    finally:
        stop_archivebox_process(server)


def test_status_works_after_migration(archive_07):
    """Status command should work after migration."""
    work_dir, _db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(work_dir, ["status"])
    assert result.returncode == 0, f"Status failed after migration: {result.stderr}"


def test_search_works_after_migration(archive_07):
    """Search command should find ALL migrated snapshots."""
    work_dir, _db_path, original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(work_dir, ["search"])
    assert result.returncode == 0, f"Search failed after migration: {result.stderr}"

    # Verify ALL snapshots appear in output
    output = result.stdout + result.stderr
    ok, msg = verify_all_snapshots_in_output(output, original_data["snapshots"])
    assert ok, msg


def test_list_works_after_migration(archive_07):
    """List command should work and show ALL migrated data."""
    work_dir, _db_path, original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(work_dir, ["snapshot", "list"])
    assert result.returncode == 0, f"List failed after migration: {result.stderr}"

    # Verify ALL snapshots appear in output
    output = result.stdout + result.stderr
    ok, msg = verify_all_snapshots_in_output(output, original_data["snapshots"])
    assert ok, msg


def test_new_schema_elements_created_after_migration(archive_07):
    """Migration should create new 0.9.x schema elements (crawls_crawl, etc.)."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    # Check that new tables exist
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {row[0] for row in cursor.fetchall()}
    conn.close()

    # 0.9.x should have crawls_crawl table
    assert "crawls_crawl" in tables, "crawls_crawl table not created during migration"


def test_snapshots_have_new_fields_after_migration(archive_07):
    """Migrated snapshots should have new 0.9.x fields (status, depth, etc.)."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    # Check snapshot table has new columns
    cursor.execute("PRAGMA table_info(core_snapshot)")
    columns = {row[1] for row in cursor.fetchall()}
    conn.close()

    # 0.9.x snapshots should have status, depth, created_at, modified_at
    required_new_columns = {"status", "depth", "created_at", "modified_at"}
    for col in required_new_columns:
        assert col in columns, f"Snapshot missing new column: {col}"


def test_add_works_after_migration(archive_07):
    """Adding new URLs should work after migration from 0.7.x."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Verify that init created the crawls_crawl table before proceeding
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='crawls_crawl'")
    table_exists = cursor.fetchone() is not None
    conn.close()
    assert table_exists, f"Init failed to create crawls_crawl table. Init stderr: {result.stderr[-500:]}"

    # Try to add a new URL after migration (use --index-only for speed)
    result = run_archivebox_migration_cmd(work_dir, ["add", "--index-only", "https://example.com/new-page"], timeout=45)
    assert result.returncode == 0, f"Add failed after migration: {result.stderr}"

    # Verify a Crawl was created for the new URL
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM crawls_crawl")
    crawl_count = cursor.fetchone()[0]
    conn.close()

    assert crawl_count >= 1, f"No Crawl created when adding URL. Add stderr: {result.stderr[-500:]}"


def test_archiveresult_status_preserved_after_migration(archive_07):
    """Migration should preserve archive result status values."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    # Get status counts
    cursor.execute("SELECT status, COUNT(*) FROM core_archiveresult GROUP BY status")
    status_counts = dict(cursor.fetchall())
    conn.close()

    # Original data has known status distribution: succeeded, failed, skipped
    assert "succeeded" in status_counts, "Should have succeeded results"
    assert "failed" in status_counts, "Should have failed results"
    assert "skipped" in status_counts, "Should have skipped results"


def test_version_works_after_migration(archive_07):
    """Version command should work after migration."""
    work_dir, _db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(work_dir, ["version"])
    assert result.returncode == 0, f"Version failed after migration: {result.stderr}"

    # Should show version info
    output = result.stdout + result.stderr
    assert "ArchiveBox" in output or "version" in output.lower(), f"Version output missing expected content: {output[:500]}"


def test_help_works_after_migration(archive_07):
    """Help command should work after migration."""
    work_dir, _db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    result = run_archivebox_migration_cmd(work_dir, ["help"])
    assert result.returncode == 0, f"Help failed after migration: {result.stderr}"

    # Should show available commands
    output = result.stdout + result.stderr
    assert "add" in output.lower() and "status" in output.lower(), f"Help output missing expected commands: {output[:500]}"


def test_no_duplicate_snapshots_after_migration(archive_07):
    """Migration should not create duplicate snapshots."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Check for duplicate URLs
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("""
        SELECT url, COUNT(*) as cnt FROM core_snapshot
        GROUP BY url HAVING cnt > 1
    """)
    duplicates = cursor.fetchall()
    conn.close()

    assert len(duplicates) == 0, f"Found duplicate URLs: {duplicates}"


def test_no_orphaned_archiveresults_after_migration(archive_07):
    """Migration should not leave orphaned ArchiveResults."""
    work_dir, db_path, _original_data = archive_07

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    ok, msg = verify_foreign_keys(db_path)
    assert ok, msg


def test_timestamps_preserved_after_migration(archive_07):
    """Migration should preserve original timestamps."""
    work_dir, db_path, original_data = archive_07
    original_timestamps = {s["url"]: s["timestamp"] for s in original_data["snapshots"]}

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT url, timestamp FROM core_snapshot")
    migrated_timestamps = {row[0]: row[1] for row in cursor.fetchall()}
    conn.close()

    for url, original_ts in original_timestamps.items():
        assert migrated_timestamps.get(url) == original_ts, f"Timestamp changed for {url}: {original_ts} -> {migrated_timestamps.get(url)}"


def test_tag_associations_preserved_after_migration(archive_07):
    """Migration should preserve snapshot-tag associations."""
    work_dir, db_path, _original_data = archive_07

    # Count tag associations before migration
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM core_snapshot_tags")
    original_count = cursor.fetchone()[0]
    conn.close()

    result = run_archivebox_migration_cmd(work_dir, ["init"], timeout=45)
    assert result.returncode == 0, f"Init failed: {result.stderr}"

    # Count tag associations after migration
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM core_snapshot_tags")
    migrated_count = cursor.fetchone()[0]
    conn.close()

    assert migrated_count == original_count, f"Tag associations changed: {original_count} -> {migrated_count}"
