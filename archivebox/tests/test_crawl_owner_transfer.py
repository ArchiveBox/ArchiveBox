"""Inactive Crawl ownership transfer preparation."""

import hashlib
import json
from pathlib import Path
import shutil
import os
import subprocess
import sys
from urllib.request import urlopen

import pytest

from archivebox.config import CONSTANTS
from archivebox.core.models import ArchiveResult, Snapshot
from django.db import connection
from archivebox.crawls.models import Crawl
from archivebox.machine.models import Machine, Process
from archivebox.plugins.discovery import get_plugin_catalog


@pytest.mark.django_db(transaction=True)
def test_admin_queues_transfer_for_daemon(tmp_path, client, django_user_model, recursive_test_site, hermetic_lib_dir):
    import sqlite3
    from contextlib import closing
    from tempfile import TemporaryDirectory
    import time

    from django.urls import reverse

    from archivebox.workers.archive_jobs import TRANSFER_WORKER_TYPE as WORKER_TYPE
    from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST
    from archivebox.tests.test_orm_helpers import use_archivebox_db

    db = tmp_path / "index.sqlite3"
    connection.ensure_connection()
    with closing(sqlite3.connect(db)) as backup:
        connection.connection.backup(backup)
    with use_archivebox_db(tmp_path):
        owner = django_user_model.objects.create_user(username="queue-original-owner")
        recipient = django_user_model.objects.create_user(username="queue-new-owner")
        admin = django_user_model.objects.create_superuser(username="queue-transfer-admin")
        staff = django_user_model.objects.create_user(username="queue-transfer-staff", is_staff=True)
        url = recursive_test_site["root_url"]
        with urlopen(url, timeout=5) as source:
            page = source.read()
        crawl = Crawl.objects.create(created_by=owner, urls=url, status=Crawl.StatusChoices.SEALED, retry_at=None)
        snapshot = Snapshot.objects.create(
            crawl=crawl,
            url=url,
            status=Snapshot.StatusChoices.SEALED,
            retry_at=None,
            fs_version=Snapshot._fs_current_version(),
        )
        original = snapshot.output_dir
        original.mkdir(parents=True)
        original_file = original / "index.html"
        original_file.write_bytes(page)
        (original / "saved.html").symlink_to("index.html")
        archived_process = Process.objects.create(machine=Machine.current(), pwd=str(original), status=Process.StatusChoices.EXITED)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            process=archived_process,
            plugin="wget",
            status=ArchiveResult.StatusChoices.SUCCEEDED,
        )
        timestamp = Path(__file__).parent / "fixtures" / "legacy_proofs" / "opentimestamps" / "stamp-tc1mgx85"
        historical_proof = Path("opentimestamps") / timestamp.name
        shutil.copytree(timestamp, original / historical_proof)
        (hook,) = get_plugin_catalog()["hashes"].filter_hooks("Snapshot")
        subprocess.run(
            [sys.executable, str(hook.path), "--url", url],
            cwd=original,
            env={**os.environ, "SNAP_DIR": str(original), "HASHES_ENABLED": "true"},
            check=True,
            capture_output=True,
            timeout=10,
        )
        hashes = (original / "hashes" / "hashes.json").read_bytes()
        checksum = (original / "hashes" / "hashes.sha256").read_bytes()
        proofs = {name: (original / historical_proof / name).read_bytes() for name in ("hashes.json", "hashes.json.ots")}
        snapshot.write_index_jsonl()
        snapshot.ensure_crawl_symlink()
        with TemporaryDirectory(prefix=".crawl-transfer-", dir=CONSTANTS.ARCHIVE_DIR) as work:
            staged = Path(work) / "index.html"
            staged.write_bytes(page)
            for route in ("archive", "static"):
                response = client.get(f"/{route}/{staged.parent.name}/{staged.name}", HTTP_HOST=WEB_TEST_HOST)
                assert response.status_code == 404
        command = reverse("admin:crawls_crawl_transfer_owner", args=[crawl.pk])
        Process.current()
        client.force_login(staff)
        rejected = client.post(command, {"username": recipient.username}, HTTP_HOST=ADMIN_TEST_HOST)
        assert rejected.status_code == 403
        assert not Process.objects.filter(worker_type=WORKER_TYPE).exists()

        client.force_login(admin)
        change = reverse("admin:crawls_crawl_change", args=[crawl.pk])
        change_form = client.get(change, HTTP_HOST=ADMIN_TEST_HOST)
        assert change_form.status_code == 200
        assert b'name="created_by"' not in change_form.content
        assert b"Transfer ownership" in change_form.content
        edited = client.post(
            change,
            {"urls": url, "config": "{}", "max_depth": "0", "status": "sealed", "label": "Reviewed", "created_by": str(recipient.pk)},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert edited.status_code == 302, getattr(edited, "context_data", {})
        edited_crawl = Crawl.objects.get(pk=crawl.pk)
        assert edited_crawl.label == "Reviewed"
        assert edited_crawl.created_by_id == owner.pk
        assert not Process.objects.filter(worker_type=WORKER_TYPE).exists()
        confirmation = client.get(command, HTTP_HOST=ADMIN_TEST_HOST)
        assert confirmation.status_code == 200
        assert b"Queue ownership transfer" in confirmation.content
        response = client.post(command, {"username": recipient.username}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 202
        job = Process.objects.get(pk=response.json()["process_id"])
        assert job.status == Process.StatusChoices.QUEUED
        assert job.cmd == ["crawl", "transfer-owner", str(crawl.pk), str(owner.pk), str(recipient.pk)]
        assert original_file.read_bytes() == page
        assert Crawl.objects.get(pk=crawl.pk).created_by_id == owner.pk
        target = CONSTANTS.USERS_DIR / recipient.username / original.relative_to(CONSTANTS.USERS_DIR / owner.username)
        assert not target.exists()

        script = """
from archivebox.config.django import setup_django
setup_django()
from archivebox.workers.runner import run_pending_crawls
run_pending_crawls(daemon=True, maintenance_only=True)
"""

        def run_daemon(job):
            logfile = tmp_path / "daemon.log"
            with logfile.open("wb") as logs:
                with subprocess.Popen(
                    [sys.executable, "-c", script],
                    cwd=tmp_path,
                    stdout=logs,
                    stderr=logs,
                ) as child:
                    try:
                        for _ in range(200):
                            job.refresh_from_db()
                            if job.status == Process.StatusChoices.EXITED or child.poll() is not None:
                                break
                            time.sleep(0.1)
                    finally:
                        if child.poll() is None:
                            child.terminate()
            assert job.status == Process.StatusChoices.EXITED, logfile.read_text()
            assert job.exit_code == 0, (job.cmd, job.stdout, job.stderr, logfile.read_text())

        run_daemon(job)
        assert Crawl.objects.get(pk=crawl.pk).created_by_id == recipient.pk
        assert not original.exists()
        assert (target / "saved.html").read_bytes() == page
        assert (target / "hashes" / "hashes.json").read_bytes() == hashes
        assert (target / "hashes" / "hashes.sha256").read_bytes() == checksum
        indexed_file = next(file for file in json.loads(hashes)["files"] if file["path"] == "index.html")
        assert hashlib.sha256((target / "index.html").read_bytes()).hexdigest() == indexed_file["hash"]
        for name, prior in proofs.items():
            assert (target / historical_proof / name).read_bytes() == prior
        (move,) = (target / "hashes" / "moves.jsonl").read_text().splitlines()
        assert CONSTANTS.ARCHIVE_DIR / json.loads(move)["after"] == target
        records = [json.loads(line) for line in (target / CONSTANTS.JSONL_INDEX_FILENAME).read_bytes().splitlines()]
        assert next(row for row in records if row["type"] == "Crawl")["created_by_id"] == recipient.pk
        archived_process.refresh_from_db()
        assert Path(archived_process.pwd) == target
        crawl.refresh_from_db()
        alias = next(path for path in crawl.output_dir.rglob("*") if path.is_symlink())
        assert alias.resolve(strict=True) == target

        from archivebox.workers.archive_jobs import DELETE_WORKER_TYPE

        deletion = client.post(
            reverse("admin:auth_user_changelist"),
            {"action": "delete_selected", "_selected_action": recipient.pk, "post": "yes"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert deletion.status_code == 302
        assert django_user_model.objects.filter(pk=recipient.pk).exists()
        assert target.is_dir() and alias.is_symlink()
        delete_job = Process.objects.get(worker_type=DELETE_WORKER_TYPE)
        assert delete_job.status == Process.StatusChoices.QUEUED
        run_daemon(delete_job)
        assert not django_user_model.objects.filter(pk=recipient.pk).exists()
        assert django_user_model.objects.filter(pk=owner.pk).exists()
        assert not target.exists()
        assert not alias.is_symlink()


@pytest.mark.django_db(transaction=True)
def test_transfer_keeps_remote_file_identity_and_changes_access(tmp_path, settings, django_user_model):
    from archivebox.crawls.owner_transfer import transfer_inactive_crawl_owner
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.workers import upload

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    owner = django_user_model.objects.create_user(username="original", is_staff=True)
    recipient = django_user_model.objects.create_user(username="recipient", is_staff=True)
    url = "https://archivebox.io/"
    crawl = Crawl.objects.create(created_by=owner, urls=url, status=Crawl.StatusChoices.SEALED, retry_at=None)
    snapshot = Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "private"}, fs_version=Snapshot._fs_current_version())
    image = (Path(__file__).parents[2] / "publicsite/assets/social-card.png").read_bytes()
    root = snapshot.output_dir
    output = root / "screenshot/screenshot.png"
    output.parent.mkdir(parents=True)
    output.write_bytes(image)
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="screenshot",
        status="succeeded",
        output_files={output.name: {"size": len(image)}},
    )
    snapshot.write_index_jsonl()
    assert snapshot.seal()
    upload("snapshot", snapshot.pk)
    row = result.file_links.get().file
    from archivebox.core.permissions import scoped_records
    from archivebox.storage.models import File

    files = File.objects.filter(pk=row.pk)
    assert scoped_records(owner, files).exists() and not scoped_records(recipient, files).exists()
    old = row.path.name
    assert (bucket / old).read_bytes() == image
    shutil.rmtree(root)
    transfer_inactive_crawl_owner(crawl.pk, recipient.pk)
    snapshot = Snapshot.objects.get(pk=snapshot.pk)
    assert snapshot.created_by == recipient
    assert scoped_records(recipient, files).exists() and not scoped_records(owner, files).exists()
    row.refresh_from_db()
    assert row.pk == result.file_links.get().file_id
    assert row.path.name == (snapshot.output_dir / "screenshot/screenshot.png").relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    assert (bucket / row.path.name).read_bytes() == image
    assert not (bucket / old).exists()
    assert not archive_storage().exists(old)
    with archive_storage().open(row.path.name) as stream:
        assert stream.read() == image
