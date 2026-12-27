"""Snapshot card and collection access through saved outputs."""

from urllib.parse import urlsplit

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import Client
from lxml.html import fromstring

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.plugins.host import host
from archivebox.tests.conftest import WEB_TEST_HOST


pytestmark = pytest.mark.django_db


def _snapshot(crawl, host_name, *, parent=None, permissions="public"):
    return Snapshot.objects.create(
        crawl=crawl,
        parent_snapshot=parent,
        url=f"https://{host_name}/",
        config={"PERMISSIONS": permissions},
    )


def test_graph_card_uses_saved_result_and_normal_preview(admin_user):
    from archivebox.core.models import ArchiveResult

    crawl = Crawl.objects.create(created_by=admin_user, urls="https://1.1.1.1/")
    snapshot = _snapshot(crawl, "1.1.1.1")
    child = _snapshot(crawl, "1.0.0.1", parent=snapshot, permissions="private")
    client = Client()
    response = client.get(snapshot.get_absolute_url(), HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert not fromstring(response.content).xpath('//div[@data-plugin-name="networkgraph"]')
    for plugin in ("parse_html_urls", "parse_dom_outlinks"):
        output = snapshot.output_dir / plugin / "urls.jsonl"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text('{"type":"Snapshot","url":"https://docs.archivebox.io/"}\n')
        result = ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin=plugin,
            status="succeeded",
            output_str=output.name,
            output_files={output.name: {"size": output.stat().st_size, "mimetype": "application/x-ndjson"}},
            output_size=output.stat().st_size,
        )
    response = client.get(snapshot.get_absolute_url(), HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    page = fromstring(response.content)
    (card,) = page.xpath('//div[@data-plugin-name="networkgraph"]')
    (source,) = page.xpath('//div[@data-plugin-name="parse_dom_outlinks"]')
    assert card.get("data-output-group") == "metadata"
    assert card.get("data-output-path") == source.get("data-output-path") == "parse_dom_outlinks/urls.jsonl"
    assert card.get("data-output-size") == "0"
    assert card.xpath('.//h4//span[@class="card-title-text"]/text()') == ["Graph"]
    assert card.xpath('.//a[@target="preview"]/@href') == [card.get("data-preview-url")] * 2
    (frame,) = card.xpath(".//iframe")
    assert frame.get("sandbox") == source.xpath(".//iframe/@sandbox")[0] == "allow-scripts allow-same-origin"
    url = urlsplit(frame.get("src"))
    assert url.path == urlsplit(source.xpath(".//iframe/@src")[0]).path
    assert url.path.endswith(f"/_card/{result.pk}")
    origin = url.netloc or WEB_TEST_HOST
    thumbnail = client.get(url.path + "?" + url.query, HTTP_HOST=origin)
    assert thumbnail.status_code == 200
    assert b"networkGraph(" in thumbnail.content
    assert not fromstring(thumbnail.content).xpath("//iframe")
    assert client.get(url.path + "?card=responses_html", HTTP_HOST=origin).status_code == 404
    assert client.get("/_card/networkgraph", HTTP_HOST=origin).status_code == 404
    preview = urlsplit(card.get("data-preview-url"))
    document = client.get(preview.path + "?" + preview.query, HTTP_HOST=origin)
    assert document.status_code == 200
    assert b"networkGraph(" in document.content
    assert child.url.encode() not in document.content
    assert b"Discovered URLs" in client.get(preview.path + "?preview=1", HTTP_HOST=origin).content


def test_collection_does_not_trust_presentation_cookie(rf, admin_user):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    snapshot = _snapshot(crawl, "archivebox.io")
    request = rf.get("/", HTTP_COOKIE="archivebox_admin_logged_in=1")
    request.user = AnonymousUser()
    with pytest.raises(PermissionDenied):
        host.collection_records(request, root=str(snapshot.pk))
    with pytest.raises(PermissionDenied):
        host.outlink_records(request, ids=[str(snapshot.pk)])


def test_collection_resolves_exact_capture_urls_and_discovered_parents(rf, admin_user):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    parent = _snapshot(crawl, "first-parent.example", permissions="private")
    other = _snapshot(crawl, "archive.org")
    selected = _snapshot(crawl, "archivebox.io", parent=parent)
    later_crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    latest = _snapshot(later_crawl, "archivebox.io", parent=other)
    child = _snapshot(crawl, "www.python.org", parent=selected)

    request = rf.get("/")
    request.user = admin_user
    # ID lookups retain the chosen capture and its immediate family. A URL
    # lookup must retain all recaptures so each discovery remains attributable.
    family = host.collection_records(request, root=str(selected.pk))["records"]
    assert family[0]["id"] == selected.pk
    assert {row["id"]: row["parent"] for row in family} == {parent.pk: None, selected.pk: parent.pk, child.pk: selected.pk}
    records = host.collection_records(request, urls=[selected.url])["records"]
    assert [(row["id"], row["parent"]) for row in records] == [(selected.pk, parent.pk), (latest.pk, other.pk)]
    assert all(not row["has_urls"] for row in records)
    (record,) = host.outlink_records(request, ids=[str(selected.pk)])
    assert record["paths"] == []


def test_detail_outlinks_use_published_files_only_for_the_authorized_snapshot(
    rf,
    admin_user,
    settings,
    tmp_path,
    django_assert_num_queries,
):
    from archivebox.storage.backends import archive_storage
    from archivebox.storage.models import File

    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    snapshot = _snapshot(crawl, "archivebox.io")
    private = _snapshot(crawl, "archive.org", permissions="private")
    request = rf.get("/")
    request.user = AnonymousUser()
    directory = snapshot.output_dir / "parse_dom_outlinks"
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / "urls.jsonl"
    output.write_text('{"type":"Snapshot","url":"https://docs.archivebox.io/"}\n')
    with pytest.raises(PermissionDenied):
        host.outlink_records(request, ids=[str(snapshot.pk), str(private.pk)])

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    name = output.relative_to(archive_storage().location)
    File.objects.bulk_create([File(snapshot=snapshot, path=name.as_posix(), size=output.stat().st_size)])
    (bucket / name).parent.mkdir(parents=True)
    output.rename(bucket / name)
    with pytest.raises(PermissionDenied):
        host.outlink_records(request, ids=[str(snapshot.pk)])

    request.user = admin_user
    # A partially restored capture can have URL lists in both places.
    local = snapshot.output_dir / "parse_html_urls/urls.jsonl"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text('{"type":"Snapshot","url":"https://github.com/ArchiveBox/ArchiveBox"}\n')
    other = _snapshot(crawl, "docs.archivebox.io")
    other_name = (other.output_dir / "parse_dom_outlinks/urls.jsonl").relative_to(archive_storage().location)
    (bucket / other_name).parent.mkdir(parents=True, exist_ok=True)
    (bucket / other_name).write_text('{"type":"Snapshot","url":"https://archivebox.io/"}\n')
    File.objects.bulk_create([File(snapshot=other, path=other_name.as_posix(), size=(bucket / other_name).stat().st_size)])
    # One authorized selection and one manifest lookup for the whole batch.
    with django_assert_num_queries(2):
        records = {row["id"]: row for row in host.outlink_records(request, ids=[str(snapshot.pk), str(other.pk), str(private.pk)])}
    assert records[str(snapshot.pk)]["paths"] == ["parse_html_urls/urls.jsonl"]
    assert records[str(snapshot.pk)]["remote"] == [("https://docs.archivebox.io/", "parse_dom_outlinks")]
    assert records[str(other.pk)]["paths"] == []
    assert records[str(other.pk)]["remote"] == [("https://archivebox.io/", "parse_dom_outlinks")]
    assert records[str(private.pk)]["remote"] == []


def test_collection_batches_exact_url_lookups(rf, admin_user, django_assert_num_queries):
    request = rf.get("/")
    request.user = admin_user
    urls = ["https://docs.python.org/", "https://docs.djangoproject.com/", "https://sqlite.org/"]
    with django_assert_num_queries(1):
        assert host.collection_records(request, urls=urls) == {"records": [], "cursor": None}
    crawl = Crawl.objects.create(created_by=admin_user, urls="\n".join(urls))
    captures = [Snapshot.objects.create(crawl=crawl, url=url) for url in reversed(urls)]
    page = host.collection_records(request, urls=[*urls, *urls], limit=2)
    last = host.collection_records(request, urls=urls, after=page["cursor"], limit=2)
    assert page["cursor"] == str(captures[1].pk)
    assert last["cursor"] is None
    assert [r["url"] for r in page["records"] + last["records"]] == list(reversed(urls))
