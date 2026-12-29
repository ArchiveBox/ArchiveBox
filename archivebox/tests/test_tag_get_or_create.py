"""Regression tests for Tag.get_or_create_by_name and get_or_create_tag normalization."""

from archivebox.tests import require
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from archivebox.core.models import Snapshot, SnapshotTag, Tag
from archivebox.core.tag_util import get_or_create_tag
from archivebox.tests.conftest import api_client_request

pytestmark = pytest.mark.django_db(transaction=True)


def test_get_or_create_tag_reuses_ampersand_and_html_variants(admin_user):
    tag, created = get_or_create_tag("R&D", created_by=admin_user)
    assert created is True
    assert tag.name == "R&D"

    for variant in ("R&D", "r&d", "  R&D  ", "R&amp;D", "<b>R&D</b>"):
        existing, variant_created = get_or_create_tag(variant, created_by=admin_user)
        assert variant_created is False
        assert existing.pk == tag.pk

    direct_existing, direct_created = Tag.get_or_create_by_name("  <b>R&amp;D</b>  ")
    assert direct_created is False
    assert direct_existing.pk == tag.pk
    assert require(Tag.from_json({"name": "R&D"})).pk == tag.pk
    assert Tag.objects.filter(name__iexact="R&D").count() == 1


@pytest.mark.parametrize("raw_name", ["", "   ", "<b>   </b>", "&nbsp;"])
def test_tag_creation_rejects_empty_after_sanitization(client, api_headers, admin_user, raw_name):
    with pytest.raises(ValueError, match="Tag name is required"):
        get_or_create_tag(raw_name, created_by=admin_user)

    with pytest.raises(ValueError, match="Tag name is required"):
        Tag.get_or_create_by_name(raw_name)

    response = api_client_request(
        client,
        "post",
        reverse("api-1:tags_create"),
        payload={"name": raw_name},
        headers=api_headers,
    )
    assert response.status_code == 400
    assert not Tag.objects.filter(name="").exists()


def test_get_or_create_tag_preserves_single_pass_decoded_entities(admin_user):
    tag, created = get_or_create_tag("a &lt;b&gt;", created_by=admin_user)
    assert created is True
    assert tag.name == "a <b>"

    reused, reused_created = get_or_create_tag("a &lt;b&gt;", created_by=admin_user)
    assert reused_created is False
    assert reused.pk == tag.pk


def test_snapshot_save_tags_and_api_reuse_ampersand_tags(client, api_admin_user, api_headers, crawl, snapshot):
    second = Snapshot.objects.create(url="https://example.org/second", crawl=crawl)

    snapshot.save_tags(["Q&A", "AT&T"], created_by=api_admin_user)
    second.save_tags(["Q&A", "AT&T"], created_by=api_admin_user)

    assert set(snapshot.tags.values_list("pk", flat=True)) == set(second.tags.values_list("pk", flat=True))
    assert Tag.objects.filter(name="Q&A").count() == 1

    create_resp = api_client_request(
        client,
        "post",
        reverse("api-1:tags_create"),
        payload={"name": "Q&A"},
        headers=api_headers,
    )
    assert create_resp.status_code == 200
    assert create_resp.json()["created"] is False
    assert create_resp.json()["tag_name"] == "Q&A"

    add_url = reverse("api-1:tags_add_to_snapshot")
    with CaptureQueriesContext(connection) as queries:
        for target in (snapshot, second):
            add_resp = api_client_request(
                client,
                "post",
                add_url,
                payload={"snapshot_id": str(target.pk), "tag_name": "Arts & Crafts"},
                headers=api_headers,
            )
            assert add_resp.status_code == 200
            assert add_resp.json()["tag_name"] == "Arts & Crafts"

    if connection.vendor == "sqlite":
        transaction_queries = [query["sql"] for query in queries if query["sql"].strip().upper() in {"BEGIN", "COMMIT"}]
        assert transaction_queries == []

    assert Tag.objects.filter(name="Arts & Crafts").count() == 1


def test_snapshot_from_json_only_adds_incoming_tag_ids(snapshot):
    plain, _ = get_or_create_tag("a")
    literal, _ = get_or_create_tag("a &lt;b&gt;")
    ampersand, _ = get_or_create_tag("R&D")
    assert literal.name == "a <b>"
    assert literal.pk != plain.pk
    snapshot.add_tag_ids([literal.pk])
    original_links = dict(SnapshotTag.objects.filter(snapshot=snapshot).values_list("tag_id", "pk"))
    record = {"url": snapshot.url, "tags": ["R&amp;D", "New Tag"]}
    overrides = {"crawl": snapshot.crawl}

    imported = Snapshot.from_json(record, overrides, queue_for_extraction=False)

    assert imported is not None
    assert imported.pk == snapshot.pk
    added = Tag.objects.get(name="New Tag")
    links = dict(SnapshotTag.objects.filter(snapshot=snapshot).values_list("tag_id", "pk"))
    assert set(links) == {*original_links, ampersand.pk, added.pk}
    assert all(links[tag_id] == link_id for tag_id, link_id in original_links.items())
    assert plain.pk not in links
    assert Tag.objects.filter(name="R&D").count() == 1

    Snapshot.from_json(record, overrides, queue_for_extraction=False)
    assert dict(SnapshotTag.objects.filter(snapshot=snapshot).values_list("tag_id", "pk")) == links


@pytest.mark.parametrize("depth", [0, 1])
def test_imported_records_reuse_tags_in_any_case(crawl, snapshot, depth):
    existing, _ = get_or_create_tag("Python")
    literal, _ = get_or_create_tag("a &lt;b&gt;")
    crawl.max_depth = depth
    records = [
        {"url": "https://example.org/one", "tags": "python,Linux,a &lt;b&gt;"},
        {"url": "https://example.org/two", "tags": ["PYTHON", "linux", "&lt;b&gt;"]},
    ]

    created = crawl.create_discovered_snapshots(snapshot if depth else None, records, depth=depth)

    tags_by_url = {item.url: set(item.tags.values_list("name", flat=True)) for item in created}
    inherited = set(crawl.current_tag_names())
    assert tags_by_url == {
        "https://example.org/one": {"Python", "Linux", "a <b>"} | inherited,
        "https://example.org/two": {"Python", "Linux", "<b>"} | inherited,
    }
    assert Tag.objects.filter(name__iexact="python").get() == existing
    assert Tag.objects.filter(name__iexact="linux").count() == 1
    assert SnapshotTag.objects.filter(tag=literal).count() == 1


def test_importing_an_overlong_tag_twice_reuses_the_saved_tag(crawl):
    crawl.tags_str = ""
    crawl.save(update_fields=["tags_str", "modified_at"])
    name = "topic " * 20

    for index, tag_name in enumerate((f"{name}one", f"{name}one", f"{name}two")):
        [created] = crawl.create_discovered_snapshots(None, [{"url": f"https://example.org/{index}", "tags": tag_name}], depth=0)
        assert list(created.tags.values_list("name", flat=True)) == [name[:100]]

    assert Tag.objects.filter(name__startswith=name[:100]).count() == 1


@pytest.mark.parametrize("name", ["python", "python " * 20 + "3"])
def test_exact_spelling_wins_when_several_are_saved(crawl, name):
    crawl.tags_str = ""
    crawl.save(update_fields=["tags_str", "modified_at"])
    Tag.objects.create(name=name.upper())
    exact = Tag.objects.create(name=name)

    [created] = crawl.create_discovered_snapshots(None, [{"url": "https://example.org/one", "tags": name}], depth=0)

    assert created.tags.get() == exact
    assert Tag.get_or_create_by_name(name) == (exact, False)
