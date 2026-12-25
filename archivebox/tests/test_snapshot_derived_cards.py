"""Derived snapshot cards use the native card stack without representing saved files."""

from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.utils.html import format_html
from lxml.html import fromstring

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.plugins.discovery import get_plugin_apps
from archivebox.plugins.host import ArchiveBoxHost, host
from archivebox.tests.conftest import WEB_TEST_HOST


pytestmark = pytest.mark.django_db


def _snapshot(crawl, host_name, *, parent=None, permissions="public"):
    return Snapshot.objects.create(
        crawl=crawl,
        parent_snapshot=parent,
        url=f"https://{host_name}/",
        config={"PERMISSIONS": permissions},
    )


def test_plugin_owned_derived_card_is_not_a_saved_output(admin_user, monkeypatch):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    snapshot = _snapshot(crawl, "archivebox.io")

    def derived_card(adapter, request, *, snapshot_id):
        relationship = adapter.snapshot_relationships(request, snapshot_id=snapshot_id)
        assert relationship["root"]["id"] == str(snapshot.pk)
        return {
            "title": "Plugin view",
            "path": f"/admin/plugin-view/?snapshot={snapshot_id}",
            "output_group": "metadata",
            "thumbnail": format_html("<span>{}</span>", "Installed viewer thumbnail"),
        }

    installed_apps = get_plugin_apps()
    monkeypatch.setattr(
        "archivebox.plugins.discovery.get_plugin_apps",
        lambda: {**installed_apps, "test_viewer": SimpleNamespace(snapshot_detail_card=derived_card)},
    )
    response = Client().get(snapshot.get_absolute_url(), HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    card = fromstring(response.content).xpath('//div[@data-plugin-name="test_viewer"]')
    assert len(card) == 1
    assert card[0].get("data-output-group") == "metadata"
    assert not card[0].get("data-output-path")
    assert not card[0].get("data-preview-url")
    assert not card[0].xpath(".//iframe | .//*[@download] | .//button")
    assert "".join(card[0].xpath(".//h4/text()")).strip() == "Plugin view"
    assert card[0].xpath(".//a/@target") == ["_blank", "_blank"]
    assert all(path.endswith(f"/admin/plugin-view/?snapshot={snapshot.pk}") for path in card[0].xpath(".//a/@href"))
    assert "Installed viewer thumbnail" in card[0].text_content()
    assert not snapshot.archiveresult_set.exists()
    assert snapshot.get_html_details_context()["derived_snapshot_cards"] == ()


def test_snapshot_relationships_are_bounded_and_do_not_trust_presentation_cookie(rf, admin_user, django_assert_num_queries):
    crawl = Crawl.objects.create(created_by=admin_user, urls="https://archivebox.io/")
    parent = _snapshot(crawl, "private-parent.example", permissions="private")
    snapshot = _snapshot(crawl, "archivebox.io", parent=parent)
    _snapshot(crawl, "private-child.example", parent=snapshot, permissions="private")
    child = _snapshot(crawl, "docs.archivebox.io", parent=snapshot)
    _snapshot(crawl, "github.com", parent=snapshot, permissions="unlisted")

    request = rf.get("/", HTTP_COOKIE="archivebox_admin_logged_in=1")
    request.user = AnonymousUser()
    with django_assert_num_queries(3) as captured:
        visible = host.snapshot_relationships(request, snapshot_id=snapshot.pk, limit=1)
    assert visible["parent"] is None
    assert [row["id"] for row in visible["children"]] == [str(child.pk)]
    assert "LIMIT 1" in captured.captured_queries[-1]["sql"]

    detail_host = ArchiveBoxHost(detail_request=request, detail_snapshot=snapshot)
    with django_assert_num_queries(2):
        assert detail_host.snapshot_relationships(request, snapshot_id=snapshot.pk, limit=1) == visible
    with django_assert_num_queries(1):
        assert detail_host.snapshot_relationships(request, snapshot_id=parent.pk)["root"] is None
    with pytest.raises(PermissionDenied):
        host.collection_records(request, root=str(snapshot.pk))
    with pytest.raises(PermissionDenied):
        host.outlink_records(request, ids=[str(snapshot.pk)])
    request.user = admin_user
    assert host.snapshot_relationships(request, snapshot_id=snapshot.pk)["parent"] is None
    assert host.snapshot_relationships(request, snapshot_id=parent.pk)["root"]["id"] == str(parent.pk)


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
    detail = ArchiveBoxHost(detail_request=request, detail_snapshot=snapshot)
    directory = snapshot.output_dir / "parse_dom_outlinks"
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / "urls.jsonl"
    output.write_text('{"type":"Snapshot","url":"https://docs.archivebox.io/"}\n')
    assert detail.snapshot_outlinks(request, snapshot_id=snapshot.pk) == ["https://docs.archivebox.io/"]
    assert detail.snapshot_outlinks(request, snapshot_id=private.pk) == []
    assert ArchiveBoxHost(detail_request=request, detail_snapshot=private).snapshot_outlinks(request, snapshot_id=private.pk) == []

    bucket = tmp_path / "bucket"
    settings.STORAGES = {
        **settings.STORAGES,
        "archive_remote": {"BACKEND": "django.core.files.storage.FileSystemStorage", "OPTIONS": {"location": bucket}},
    }
    name = output.relative_to(archive_storage().location)
    File.objects.bulk_create([File(snapshot=snapshot, path=name.as_posix(), size=output.stat().st_size)])
    (bucket / name).parent.mkdir(parents=True)
    output.rename(bucket / name)
    assert detail.snapshot_outlinks(request, snapshot_id=snapshot.pk) == ["https://docs.archivebox.io/"]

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
