"""Readwise registration and native import handoff with published example data."""

import json

from archivebox.tests.conftest import run_python_cwd
from archivebox.tests.test_importers import import_site  # noqa: F401


def test_readwise_importer_preserves_metadata_and_password(initialized_archive, import_site):  # noqa: F811
    from archivebox.plugins.discovery import get_plugin_catalog

    root, url = import_site
    plugin = get_plugin_catalog()["importer_readwise"]
    assert not plugin.filter_hooks("Snapshot")
    example = json.loads((plugin.path / "examples/reader-list.json").read_text())
    example["nextPageCursor"] = None
    (root / "reader.json").write_text(json.dumps(example))
    script = """
import json, os, re
from html import unescape
from lxml.html import fromstring
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "archivebox.core.settings")
import django
django.setup()
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils.dateparse import parse_datetime
from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.importers.models import ImporterSource
from archivebox.importers.service import run_next_importer
from archivebox.plugins.discovery import get_plugin_catalog
from archivebox.workers.runner import run_crawl

user = get_user_model().objects.create_superuser(username="reader-test", password="readwise-test-password")
client = Client(HTTP_HOST="admin.archivebox.localhost:5797")
client.force_login(user)
catalog = client.get("/admin/importers/")
assert catalog.status_code == 200 and b"Readwise" in catalog.content
path = "/admin/importers/new/importer_readwise/documents/"
page = client.get(path)
assert page.status_code == 200 and b'type="password"' in page.content
data = {"name": "Reader", "setting_READWISE_TOKEN": "example-token", "setting_READWISE_LOCATION": "all", "setting_READWISE_API_URL": ENDPOINT}
response = client.post(path, data)
assert response.status_code == 302, response.content
source = ImporterSource.objects.get(name="Reader")
edit = client.get(f"/admin/importers/{source.pk}/edit/")
assert edit.status_code == 200 and b"example-token" not in edit.content
response = client.post(f"/admin/importers/{source.pk}/edit/", {**data, "setting_READWISE_TOKEN": ""})
assert response.status_code == 302, response.content
source.refresh_from_db()
assert source.settings["READWISE_TOKEN"] == "example-token"
assert client.post(f"/admin/importers/{source.pk}/preview/").status_code == 302
assert run_next_importer()
preview = source.runs.get()
assert preview.status == "succeeded", preview.message
assert len(preview.items) == 3 and not Crawl.objects.exists()
source.refresh_from_db()
assert source.checkpoint == {}
assert client.post(f"/admin/importers/{source.pk}/import/").status_code == 302
assert run_next_importer()
run = source.runs.get(action="import")
assert run.status == "succeeded", run.message
assert run.crawl.config["PARSER"] == "jsonl"
# Verify the imported metadata survives completion without recapturing the original pages.
run_crawl(str(run.crawl_id), selected_plugins=[], show_progress=False)
run.crawl.refresh_from_db()
assert run.crawl.status == Crawl.StatusChoices.SEALED
examples = json.loads((get_plugin_catalog()["importer_readwise"].path / "examples/reader-list.json").read_text())["results"]
assert Snapshot.objects.count() == len(examples)
for document in examples:
    snapshot = Snapshot.objects.get(url=document["source_url"])
    assert snapshot.title == document["title"], (snapshot.title, document["title"])
    assert snapshot.bookmarked_at == parse_datetime(document["saved_at"])
    assert snapshot.depth == 0
other_crawl = Crawl.objects.create(urls="https://example.org/unrelated", created_by=user)
other = Snapshot.objects.create(crawl=other_crawl, url="https://example.org/unrelated", title="Unrelated capture")
for page_url in (f"/admin/importers/runs/{run.pk}/", f"/admin/crawls/crawl/{run.crawl_id}/change/"):
    response = client.get(page_url)
    assert response.status_code == 200, response.content
    html = response.content.decode()
    # The reusable changelist adds its own CSS class. Check the snapshot
    # widget by class membership and require both controls inside that widget.
    widget, = fromstring(html).find_class("snapshot-changelist-widget")
    assert widget.xpath('.//*[@id="result_list"]')
    assert widget.xpath('.//*[@data-export-format="wacz"]')
    for snapshot in Snapshot.objects.filter(crawl=run.crawl):
        assert f'value="{snapshot.pk}"' in html
    assert f'value="{other.pk}"' not in html
filtered = client.get(f"/admin/importers/runs/{run.pk}/", {"q": examples[0]["title"], "search_mode": "meta"})
assert filtered.status_code == 200
assert filtered.content.count(b'name="_selected_action"') == 1
action_url = unescape(re.search(r'<form id="changelist-form"[^>]*action="([^"]+)"', filtered.content.decode())[1])
selected = Snapshot.objects.get(url=examples[0]["source_url"])
action = client.post(action_url, {"action": "add_tags", "tags": "inline-action-test", "index": "0", "select_across": "1", "_selected_action": str(selected.pk)})
assert action.status_code == 302
assert list(Snapshot.objects.filter(tags__name="inline-action-test").values_list("pk", flat=True)) == [selected.pk]
scoped = client.get(f"/admin/importers/runs/{run.pk}/", {"crawl_id": str(other_crawl.pk)})
assert scoped.status_code == 200
assert scoped.content.count(b'name="_selected_action"') == len(examples)
assert f'value="{other.pk}"'.encode() not in scoped.content
assert b'id="result_list"' not in client.get(f"/admin/importers/runs/{preview.pk}/").content
source.refresh_from_db()
assert "updated_after" in source.checkpoint
print("Readwise catalog, form, preview, import, and persisted snapshot metadata verified")
"""
    script = "ENDPOINT = " + repr(f"{url}/reader.json") + "\n" + script
    stdout, stderr, code = run_python_cwd(script, cwd=initialized_archive, timeout=120)
    assert code == 0, stdout + stderr
    assert "persisted snapshot metadata verified" in stdout
