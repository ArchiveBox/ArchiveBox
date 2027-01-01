import asyncio
import hashlib
import os
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from archivebox.config.constants import CONSTANTS
from archivebox.core.models import Snapshot
from archivebox.core.routes_util import build_snapshot_url
from archivebox.crawls.models import Crawl
from archivebox.personas.models import Persona
from archivebox.workers.runner import CrawlRunner


@pytest.mark.django_db(transaction=True)
def test_capture_dedup_scope_and_verified_backfill(admin_user, client):
    other = get_user_model().objects.create(username="another")
    persona = Persona.objects.create(created_by=admin_user, name="dedup")

    def capture(owner, profile=None, visibility="public", enabled=True):
        url = "https://example.org/archive"
        crawl = Crawl.objects.create(
            created_by=owner,
            persona=profile,
            urls=url,
            config={"PLUGINS": "hashes", "HASHES_COLLECTION_DEDUP": enabled, "PERMISSIONS": visibility},
        )
        snap = Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": visibility})
        dest = snap.output_dir / "download" / "content.txt"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"content")
        dest.with_name("empty.txt").touch()
        dest.with_name("other.bin").write_bytes(b"different")
        asyncio.run(CrawlRunner(crawl).run())
        snap.refresh_from_db()
        assert snap.status == "sealed"
        assert snap.archiveresult_set.filter(plugin="hashes", status="succeeded").exists()
        return dest

    first = capture(admin_user)
    disabled = capture(admin_user, enabled=False)
    assert not disabled.samefile(first)
    linked = capture(admin_user)
    assert linked.samefile(first)
    assert linked.with_name("empty.txt").samefile(first.with_name("empty.txt"))
    foreign = [capture(other), capture(admin_user, persona), capture(admin_user, visibility="private")]
    assert all(not path.samefile(first) for path in foreign)
    disabled.write_bytes(b"changed")  # Historical manifest has same length and obsolete digest.
    call_command("dedupe_files")
    assert disabled.read_bytes() == b"changed" and not disabled.samefile(first)
    url = urlsplit(build_snapshot_url(disabled.parents[1].name, "download/content.txt"))

    def read(target):
        disabled.unlink(missing_ok=True)
        disabled.symlink_to(os.path.relpath(target, disabled.parent))
        response = client.get(url.path, {"raw": "1"}, HTTP_HOST=url.netloc, HTTP_RANGE="bytes=1-3")
        try:
            return response.status_code, b"".join(response.streaming_content) if response.streaming else b""
        finally:
            response.close()

    assert read(first) == (206, b"ont")
    assert read(linked) == (206, b"ont")
    # An unrelated retained output in the same scope is still the wrong file.
    assert read(first.with_name("other.bin"))[0] == 404
    unarchived = first.with_name("unarchived")
    unarchived.write_bytes(b"unarchived")
    for denied in (*foreign, unarchived):
        assert read(denied)[0] == 404
    source_snapshot = Snapshot.objects.get(pk=first.parents[1].name)
    source_snapshot.crawl.persona = persona
    source_snapshot.crawl.save(update_fields=["persona"])
    assert read(first)[0] == 404
    # A snapshot grant for the destination must not authorize even a matching
    # retained file in another private snapshot.
    from django.test import Client
    from archivebox.core.routes_util import get_admin_host

    private_source = foreign[-1]
    private_link = capture(admin_user, visibility="private")
    private_id = private_link.parents[1].name
    private_url = urlsplit(build_snapshot_url(private_id, "download/content.txt"))
    admin = Client()
    admin.force_login(admin_user)
    grant = admin.get(
        f"/admin/core/snapshot/auth/?snapshot={private_id}&next={private_url.path}",
        HTTP_HOST=get_admin_host(),
    )
    assert grant.status_code == 302
    target = urlsplit(grant["Location"])
    assert client.get(f"{target.path}?{target.query}", HTTP_HOST=target.netloc).status_code == 302
    with closing(client.get(private_url.path, HTTP_HOST=private_url.netloc)) as response:
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == b"content"
    private_link.unlink()
    private_link.symlink_to(os.path.relpath(private_source, private_link.parent))
    with closing(client.get(private_url.path, HTTP_HOST=private_url.netloc)) as response:
        assert response.status_code == 404
    first.unlink()
    assert linked.read_bytes() == b"content"
    elected = capture(admin_user)
    assert os.path.isfile(elected)
    assert capture(admin_user).samefile(elected)
    # The index is a lookup hint. Even identical bytes at an unarchived
    # source path must never become the backing file for a captured output.
    private = elected.with_name("unarchived")
    private.write_bytes(elected.read_bytes())
    with closing(sqlite3.connect(CONSTANTS.DATA_DIR / "hashes.sqlite3")) as db, db:
        changed = db.execute(
            "UPDATE files SET path=? WHERE snapshot=? AND hash=?",
            ("download/unarchived", Snapshot.objects.get(pk=elected.parents[1].name).pk.bytes, hashlib.sha256(b"content").digest()),
        )
        assert changed.rowcount == 1
    assert not capture(admin_user).samefile(private)


@pytest.mark.django_db(transaction=True)
def test_dedup_keeps_surviving_file_when_storage_cannot_share(admin_user, client):
    from archivebox.core.collection_dedupe import replace

    crawl = Crawl.objects.create(created_by=admin_user, urls="https://example.org/retained")
    first = Snapshot.objects.create(crawl=crawl, url="https://example.org/first", status="sealed")
    second = Snapshot.objects.create(crawl=crawl, url="https://example.org/second", status="sealed")
    source = first.output_dir / "download" / "content.txt"
    retained = second.output_dir / "download" / "content.txt"
    for path in (source, retained):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"retained capture")
    # Exercise the real replacement path after the runner has learned that
    # this device pair does not support either safe sharing method.
    pair = (source.stat().st_dev, retained.stat().st_dev)
    outcome = replace(source, retained, {(*pair, "hardlink"), (*pair, "clone")})
    first_id = first.pk
    first.delete()
    assert not source.exists() and not Snapshot.objects.filter(pk=first_id).exists()
    assert Snapshot.objects.filter(pk=second.pk).exists()
    assert retained.read_bytes() == b"retained capture"
    assert outcome == "kept" and not retained.is_symlink()

    url = urlsplit(build_snapshot_url(str(second.pk), "download/content.txt"))
    response = client.get(url.path, {"raw": "1"}, HTTP_HOST=url.netloc, HTTP_RANGE="bytes=0-7")
    try:
        assert response.status_code == 206
        assert b"".join(response.streaming_content) == b"retained"
    finally:
        response.close()


@pytest.mark.django_db(transaction=True)
def test_shared_download_opens_and_exports_without_original(admin_user, client, tmp_path, settings):
    import json
    from pathlib import Path
    from zipfile import ZipFile

    from archivebox.core.models import ArchiveResult

    image = (Path(__file__).parent / "fixtures/redirected-image/image.png").read_bytes()
    url = "https://upload.wikimedia.org/wikipedia/commons/3/3f/Fronalpstock_big.jpg"
    relative = "gallerydl/image.png"

    def capture(previous=None):
        crawl = Crawl.objects.create(created_by=admin_user, urls=url, config={"PLUGINS": "hashes", "PERMISSIONS": "public"})
        snapshot = Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "public"})
        output = snapshot.output_dir / relative
        output.parent.mkdir(parents=True)
        output.write_bytes(image)
        asyncio.run(CrawlRunner(crawl).run())
        snapshot.refresh_from_db()
        assert snapshot.status == "sealed"
        if previous:
            # Snapshot authorizes retained links against two sealed inventories.
            # Each capture must hash its own bytes before the files are shared.
            output.unlink()
            output.symlink_to(os.path.relpath(previous.output_dir / relative, output.parent))
        assert snapshot.hashes_index[relative]["hash"] == hashlib.sha256(image).hexdigest()
        return snapshot

    original = capture()
    later = capture(original)
    result = ArchiveResult.objects.create(snapshot=later, plugin="gallerydl", status="succeeded", output_str=relative)
    result.update_output_metadata_from_filesystem(full_scan=True)
    assert result.output_file_map()["image.png"]["size"] == len(image)
    assert (later.output_dir / relative).is_symlink()
    snapshot_location = urlsplit(build_snapshot_url(str(later.pk), relative))
    response = client.get(snapshot_location.path, {"raw": "1"}, HTTP_HOST=snapshot_location.netloc, HTTP_RANGE="bytes=1-3")
    assert response.status_code == 206
    assert b"".join(response.streaming_content) == image[1:4]
    destination = tmp_path / "portable"
    call_command("site_export", query=f"id={later.pk}", format="html_zip", destination=str(destination))
    with ZipFile(destination / "site.zip") as archive:
        root = later.static_archive_path
        assert f"{original.static_archive_path}/{relative}" not in archive.namelist()
        assert archive.read(f"{root}/{relative}") == image
        inventory = json.loads(archive.read(f"{root}/hashes/hashes.json"))
        assert any(item["path"] == relative and item["hash"] == hashlib.sha256(image).hexdigest() for item in inventory["files"])
        assert b"image.png" in archive.read(f"{root}/index.html")

    # An older download can be on a different host. Use the same two
    # completed captures for each placement so the real inventories and
    # current permissions decide access.
    from django.core.files.storage import storages
    from archivebox.storage.workers import reconcile

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    settings.ARCHIVE_STORAGE_CACHE_MAX_BYTES = 0
    storage = storages["archive"]
    reconcile(storage, {})
    source = original.output_dir / relative
    link = later.output_dir / relative
    target = os.readlink(link)
    key = link.relative_to(CONSTANTS.ARCHIVE_DIR).as_posix()
    marker = bucket / (key + ".rclonelink")
    body = bucket / source.relative_to(CONSTANTS.ARCHIVE_DIR)
    assert os.fsdecode(marker.read_bytes()) == target
    assert body.read_bytes() == image
    # The downloader may run on a node where neither file exists. An
    # explicit GET can discover an unlisted key, but directory listings,
    # HEAD and a subsequent re-run all need the symlink path in storage_file.
    from archivebox.storage.backends import restore_snapshot

    link.unlink()
    source.unlink()
    assert storage.exists(key)
    assert storage.size(key) == len(image)
    with closing(client.head(snapshot_location.path, {"raw": "1"}, HTTP_HOST=snapshot_location.netloc)) as response:
        assert response.status_code == 200
        assert int(response["Content-Length"]) == len(image)
    from archivebox.storage.maintenance import rescan_snapshot
    from archivebox.storage.models import File

    File.objects.filter(snapshot=later, path=key).delete()
    later.refresh_from_db()
    rescan_snapshot(later, storage)
    assert storage.size(key) == len(image)
    assert not source.exists() and not link.is_symlink()
    restore_snapshot(later, "gallerydl")
    assert link.is_symlink() and os.readlink(link) == target
    assert link.samefile(source) and link.read_bytes() == image
    for local_link, local_body in ((False, False), (True, False), (False, True), (True, True)):
        if not local_link:
            link.unlink(missing_ok=True)
        if not local_body:
            source.unlink(missing_ok=True)
        for snapshot in (later, original):
            for filename in ("hashes.json", "hashes.sha256"):
                (snapshot.output_dir / "hashes" / filename).unlink(missing_ok=True)
        with closing(
            client.get(snapshot_location.path, {"raw": "1"}, HTTP_HOST=snapshot_location.netloc, HTTP_RANGE="bytes=1-3"),
        ) as response:
            assert response.status_code == 206, (local_link, local_body)
            assert b"".join(response.streaming_content) == image[1:4]
        assert os.readlink(link) == target and link.samefile(source)
        assert link.read_bytes() == image
        if not local_link and not local_body:
            marker.rename(tmp_path / "alias")
        elif local_link and not local_body:
            (tmp_path / "alias").rename(marker)
            body.rename(tmp_path / "body")
        elif not local_link and local_body:
            marker.rename(tmp_path / "alias")
    (tmp_path / "alias").rename(marker)
    (tmp_path / "body").rename(body)
    link.unlink()
    source.unlink()
    original.config = {"PERMISSIONS": "private"}
    original.save(update_fields=["config"])
    with closing(client.get(snapshot_location.path, {"raw": "1"}, HTTP_HOST=snapshot_location.netloc, HTTP_RANGE="bytes=1-3")) as response:
        assert response.status_code == 404
    assert not source.exists() and not link.is_symlink()
