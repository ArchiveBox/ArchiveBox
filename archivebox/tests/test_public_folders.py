import re
import sqlite3

import pytest
from django.db import connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from archivebox.core.models import Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import WEB_TEST_HOST

pytestmark = pytest.mark.django_db


@pytest.fixture
def public_folder_data(admin_user, settings):
    settings.CONFIG = settings.CONFIG.model_copy(update={"PUBLIC_INDEX": True, "SNAPSHOTS_PER_PAGE": 2})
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
    assert [folder.pk for folder in tree[:3]] == [other.pk, parent.pk, child.pk]
    assert [folder.path_label for folder in tree[3:]] == ["Sizes", "Sizes / <1mb", "Years", f"Years / {snapshots[0].bookmarked_at.year}"]
    assert len(response.context["object_list"]) == 2
    assert all(snapshot.folder_id == child.pk for snapshot in response.context["object_list"])
    html = response.content.decode()
    for forbidden in [
        private.name,
        unlisted.name,
        empty.name,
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
    for folder_id in [private.pk, unlisted.pk, empty.pk, "999999999", "invalid"]:
        response = client.get("/public/", {"folder": folder_id}, HTTP_HOST=WEB_TEST_HOST)
        assert response.status_code == 404


def test_public_folder_tree_uses_bounded_indexed_exists_queries(public_folder_data):
    with CaptureQueriesContext(connection) as queries:
        tree = Folder.tree(public=True)
    assert len(queries) == 3
    assert all("COUNT(" not in query["sql"].upper() for query in queries)
    sql = queries[0]["sql"]
    assert "EXISTS" in sql.upper()
    assert "COUNT(" not in sql.upper()
    assert len(tree) == 7
    if connection.vendor == "sqlite":
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql)
            plan = str(cursor.fetchall())
        assert "snapshot_folder_public_idx" in plan


def test_public_sidebar_batches_compiled_rules_within_database_limit(public_folder_data):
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
    if connection.vendor == "sqlite":
        Folder.objects.create(name="Links oversized", rules={"op": "OR", "rules": [rule(0, 5), rule(1, 5)]})
        previous = connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
    try:
        visible = Folder.tree(public=True, path_pattern=re.compile("^Links "))
        assert {folder.name for folder in visible} == {"Links 0", "Links 1", "Links 2"}
    finally:
        if connection.vendor == "sqlite":
            connection.connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_public_folder_tree_seeks_index_with_skewed_assignments(admin_user):
    folder = Folder.objects.create(name="Research")
    Folder.objects.bulk_create([Folder(name=f"Empty folder {index}") for index in range(100)])
    crawl = Crawl.objects.create(urls="https://example.com/", created_by=admin_user, config={"PERMISSIONS": "public"})
    Snapshot.objects.bulk_create(
        [
            Snapshot(crawl=crawl, folder=folder, url=f"https://example.com/article/{index}", timestamp=str(1900930000 + index))
            for index in range(1_000)
        ],
    )
    try:
        with transaction.atomic():
            if connection.vendor == "sqlite":
                with connection.cursor() as cursor:
                    cursor.execute("ANALYZE core_snapshot")

            with CaptureQueriesContext(connection) as queries:
                visible = Folder.tree(public=True)
                assert visible[0].pk == folder.pk
                assert [entry.name for entry in visible[1:]] == ["Sizes", "<1mb", "Years", str(crawl.created_at.year)]

            if connection.vendor == "sqlite":
                with connection.cursor() as cursor:
                    cursor.execute("EXPLAIN QUERY PLAN " + queries[0]["sql"])
                    details = [row[-1] for row in cursor.fetchall()]
                assert any("SEARCH" in line and "snapshot_folder_public_idx" in line for line in details), details
            transaction.set_rollback(True)
    finally:
        if connection.vendor == "sqlite":
            # Rolling back sqlite_stat1 does not reload SQLite's in-memory
            # estimates. Restore the prior planner state as well, so later
            # collections cannot inherit this deliberately skewed fixture.
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE sqlite_schema")


@override_settings(PUBLIC_INDEX=True)
def test_public_folder_visibility_updates_immediately(client, public_folder_data):
    parent, child, _, _, _, _, snapshots = public_folder_data
    assert client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 200
    for snapshot in snapshots[:3]:
        snapshot.config = {"PERMISSIONS": "private"}
        snapshot.save()
    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert parent.name.encode() not in response.content
    assert child.name.encode() not in response.content
    assert client.get("/public/", {"folder": child.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404
