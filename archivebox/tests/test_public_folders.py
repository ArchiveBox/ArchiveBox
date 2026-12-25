import re
import sqlite3

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from archivebox.core.models import Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.fixture
def public_folder_data(admin_user):
    set_machine_config(PUBLIC_INDEX=True, SNAPSHOTS_PER_PAGE=2)
    parent = Folder.objects.create(name="Public parent")
    child = Folder.objects.create(name="Public child", parent=parent)
    private = Folder.objects.create(name="Private-only folder", parent=parent)
    unlisted = Folder.objects.create(name="Unlisted-only folder")
    empty = Folder.objects.create(name="Empty folder")
    other = Folder.objects.create(name="Other public folder")
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    snapshots = []
    for name, folder, permission in [
        ("public-one", child, "public"),
        ("public-two", child, "public"),
        ("public-three", child, "public"),
        ("private-one", private, "private"),
        ("unlisted-one", unlisted, "unlisted"),
        ("private-mixed", child, "private"),
        ("unlisted-mixed", child, "unlisted"),
        ("other-public", other, "public"),
    ]:
        snapshots.append(
            Snapshot.objects.create(
                url=f"https://example.com/{name}",
                title=name,
                crawl=crawl,
                folder=folder,
                config={"PERMISSIONS": permission},
            ),
        )
    return parent, child, private, unlisted, empty, other, snapshots


@override_settings(PUBLIC_INDEX=True)
def test_public_sidebar_filters_paths_and_paginated_snapshots(client, public_folder_data):
    parent, child, private, unlisted, empty, other, snapshots = public_folder_data
    response = client.get("/public/", {"folder": parent.pk}, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    tree = response.context["folder_tree"]
    assert {f.pk for f in tree} == set(Folder.objects.values_list("pk", flat=True))
    assert [f.pk for f in tree if f in (parent, child, private, unlisted, empty, other)] == [
        empty.pk,
        other.pk,
        parent.pk,
        private.pk,
        child.pk,
        unlisted.pk,
    ]
    assert [f.path_label for f in tree if f.parent_id == parent.pk] == [
        "Public parent / Private-only folder",
        "Public parent / Public child",
    ]
    assert len(response.context["object_list"]) == 2
    assert all(snapshot.folder_id == child.pk for snapshot in response.context["object_list"])
    html = response.content.decode()
    for forbidden in [
        "private-one",
        "unlisted-one",
        "folder-new",
        "folder-edit",
        "folder-drop-target",
        'id="folder-dialog"',
        "private-mixed",
        "unlisted-mixed",
        "other-public",
    ]:
        assert forbidden not in html
    assert f'name="folder" value="{parent.pk}"' in html
    response = client.get("/public/", {"folder": parent.pk, "page": 2}, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert len(response.context["object_list"]) == 1
    assert response.context["object_list"][0].folder_id == child.pk
    assert response.context["public_snapshot_count"] == 3
    response = client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST)
    assert [folder.pk for folder in response.context["folder_breadcrumbs"]] == [parent.pk, child.pk]
    for folder_id in [private.pk, unlisted.pk, empty.pk]:
        response = client.get("/public/", {"folder": folder_id}, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 200
        assert response.context["object_list"] == []
    for folder_id in ["999999999", "invalid"]:
        response = client.get("/public/", {"folder": folder_id}, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 404


def test_public_folder_tree_reads_only_folder_metadata(public_folder_data):
    with CaptureQueriesContext(connection) as queries:
        tree = Folder.tree(public=True)
    assert len(queries) == 1
    sql = queries[0]["sql"]
    assert 'FROM "core_folder"' in sql
    assert "core_snapshot" not in sql and "EXISTS" not in sql and "COUNT(" not in sql
    assert {f.pk for f in tree} == set(Folder.objects.values_list("pk", flat=True))


def test_public_sidebar_never_compiles_unrelated_rules(public_folder_data):
    snapshots = public_folder_data[-1]

    def rule(index, count):
        if count == 1:
            values = [snapshots[index].url, *(f"https://news.ycombinator.com/item?id={index * 100 + n}" for n in range(99))]
            return {"field": "url", "lookup": "in", "value": values}
        return {"op": "OR", "rules": [rule(index, 1), rule(index, count - 1)]}

    for index in range(4):
        Folder.objects.create(name=f"Links {index}", rules=rule(index, 4))
    # Exercise SQLite's real variable cap. Each folder fits individually,
    # but three such rules cannot be combined in one 999-parameter statement.
    previous = None
    if connection.vendor == "sqlite":
        Folder.objects.create(name="Links oversized", rules={"op": "OR", "rules": [rule(0, 5), rule(1, 5)]})
        previous = connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    try:
        visible = Folder.tree(public=True, path_pattern=re.compile("^Links "))
        expected = {f"Links {i}" for i in range(4)}
        if connection.vendor == "sqlite":
            expected.add("Links oversized")
        assert {folder.name for folder in visible} == expected
    finally:
        if connection.vendor == "sqlite":
            assert previous is not None
            connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_public_folder_tree_ignores_skewed_assignments(admin_user):
    folder = Folder.objects.create(name="Research")
    Folder.objects.bulk_create([Folder(name=f"Empty folder {index}") for index in range(100)])
    crawl = Crawl.objects.create(urls="https://example.com/", created_by=admin_user, config={"PERMISSIONS": "public"})
    Snapshot.objects.bulk_create(
        [
            Snapshot(crawl=crawl, folder=folder, url=f"https://example.com/article/{index}", timestamp=str(1900930000 + index))
            for index in range(1_000)
        ],
    )
    with CaptureQueriesContext(connection) as queries:
        visible = Folder.tree(public=True)
    assert len(queries) == 1
    assert "core_snapshot" not in queries[0]["sql"]
    assert {entry.pk for entry in visible} == set(Folder.objects.values_list("pk", flat=True))


@override_settings(PUBLIC_INDEX=True)
def test_public_folder_visibility_updates_immediately(client, public_folder_data):
    parent, child, _, _, _, _, snapshots = public_folder_data
    assert client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 200
    for snapshot in snapshots[:3]:
        snapshot.config = {"PERMISSIONS": "private"}
        snapshot.save()
    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert parent.name.encode() in response.content
    assert child.name.encode() in response.content
    assert client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST).context["object_list"] == []
    parent.refresh_from_db()
    parent.permissions = "private"
    parent.save(update_fields=["permissions"])
    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert parent.name.encode() not in response.content
    assert child.name.encode() not in response.content
    assert client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404
