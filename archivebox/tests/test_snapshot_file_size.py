import os

import pytest

from django.db import connection
from django.test.utils import CaptureQueriesContext

from archivebox.core.models import ArchiveResult
from archivebox.core.routes_util import get_snapshot_host


@pytest.mark.django_db
def test_file_browser_counts_distinct_saved_paths_without_descending(snapshot, client, monkeypatch):
    snapshot.config = {"PERMISSIONS": "public"}
    snapshot.save(update_fields=["config"])
    root = snapshot.output_dir
    nested = root / "wget" / "videos"
    nested.mkdir(parents=True, exist_ok=True)
    with (nested / "movie.mp4").open("wb") as movie:
        movie.truncate(7_500_000_000)
    (root / "unknown").mkdir()
    records = [
        {"plugin": "wget", "hook_name": "capture", "output_files": {"videos/movie.mp4": {"size": 7_500_000_000}}},
        {"plugin": "wget", "hook_name": "retry", "output_files": {"wget/videos/movie.mp4": {"size": 7_500_000_000}}},
        {
            "plugin": "extractor",
            "hook_name": "reference",
            "output_files": {"wget/videos/movie.mp4": {"size": 7_500_000_000, "root_relative": True}},
        },
    ]
    for values in records:
        ArchiveResult.objects.create(snapshot=snapshot, status="succeeded", output_size=7_500_000_000, **values)

    real_scandir = os.scandir

    def no_nested_scan(path):
        if not isinstance(path, int) and os.fspath(path) in (os.fspath(root / "wget"), os.fspath(nested)):
            raise AssertionError(f"Unexpected nested scan: {path}")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", no_nested_scan)
    host = get_snapshot_host(str(snapshot.pk))
    with CaptureQueriesContext(connection) as queries:
        response = client.get("/", {"files": "1"}, HTTP_HOST=host)
    manifest_queries = [query["sql"] for query in queries if '."output_size" > 0' in query["sql"] and '."output_files"' in query["sql"]]
    assert len(manifest_queries) == 1
    assert response.status_code == 200
    assert b'data-name="wget/" data-size="7500000000"' in response.content
    assert "≈7.5 GB".encode() in response.content
    assert b'data-name="unknown/" data-size="0"' in response.content

    snapshot.config = {"PERMISSIONS": "private"}
    snapshot.save(update_fields=["config"])
    denied = client.get("/", {"files": "1"}, HTTP_HOST=host)
    assert denied.status_code == 302
    assert "replay-auth" in denied["Location"]
