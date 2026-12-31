"""Library organization exercised through the real admin and database."""

from archivebox.tests import response_body
from datetime import timedelta
import pytest

from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("view", ["/admin/core/snapshot/", "/admin/core/snapshot/grid/", "/admin/core/snapshot/?_embedded=crawl"])
def test_move_destination_labels_match_refreshed_folder_paths(admin_client, view):
    from archivebox.core.models import Folder
    from django_smart_folders.models import CHILDREN_RULES

    parent = Folder.objects.create(name="2026", rules=CHILDREN_RULES, position=0)
    child = Folder.objects.create(name="OneTab", parent=parent)
    nested = Folder.objects.create(name="Reading", parent=child)
    other = Folder.objects.create(name="2025", position=1)
    duplicate = Folder.objects.create(name="OneTab", parent=other)
    smart = Folder.objects.create(name="Smart", rules={"field": "url", "lookup": "icontains", "value": "example"}, position=2)
    limited = Folder.objects.create(name="Limited", rules={**CHILDREN_RULES, "sort": "-created_at", "limit": 2})
    expected = {
        **{str(f.pk): f.name for f in Folder.objects.filter(name__in=["🗂️ Media Types", "Sizes", "Years"])},
        str(parent.pk): "2026",
        str(child.pk): "2026 / OneTab",
        str(nested.pk): "2026 / OneTab / Reading",
        str(other.pk): "2025",
        str(duplicate.pk): "2025 / OneTab",
        str(limited.pk): "Limited",
    }
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        response = admin_client.get(view, HTTP_HOST=ADMIN_TEST_HOST)
    folder_reads = [query["sql"] for query in queries if 'FROM "core_folder"' in query["sql"]]
    assert len(folder_reads) == 1, folder_reads
    assert response.status_code == 200
    field = response.context["action_form"].fields["folder_destination"]

    def search_destinations():
        results = admin_client.get("/api/v1/core/folders/autocomplete/", {"destination": "true"}, HTTP_HOST=ADMIN_TEST_HOST)
        assert results.status_code == 200, results.content
        return {choice["id"]: choice["name"] for choice in results.json()["choices"]}

    assert b'data-picker-destination="true"' in response.content
    assert f'value="{nested.pk}"'.encode() not in response.content
    assert search_destinations() == expected
    assert field.queryset.filter(pk=parent.pk).exists()
    assert not field.queryset.filter(pk=smart.pk).exists()
    assert field.queryset.filter(pk=limited.pk).exists()

    renamed = admin_client.post(
        "/admin/core/folder/save/",
        {"folder_id": str(child.pk), "name": "Bookmarks", "parent": str(parent.pk), "refresh_tree": "1"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert renamed.status_code == 200, renamed.content
    tree = renamed.json()["folder_html"]
    assert renamed.json()["path_label"] == "2026 / Bookmarks"
    assert "folder_choices" not in renamed.json()
    assert "move_folder_choices" not in renamed.json()
    assert 'title="2026 / Bookmarks"' in tree
    children = admin_client.get("/admin/core/snapshot/sidebar/", {"parent": child.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert children.status_code == 200
    assert 'title="2026 / Bookmarks / Reading"' in children.json()["html"]
    labels = search_destinations()
    assert labels[str(child.pk)] == "2026 / Bookmarks"
    assert labels[str(nested.pk)] == "2026 / Bookmarks / Reading"


def test_initial_folder_sidebar_reuses_picker_tree_and_limits_roots(admin_client):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.models import Folder
    from django_smart_folders.models import CHILDREN_RULES

    roots = Folder.objects.bulk_create([Folder(name=f"Folder {i:03d}", position=i, rules=CHILDREN_RULES) for i in range(105)])
    selected = Folder.objects.create(name="Nested", parent=roots[-1])
    with CaptureQueriesContext(connection) as queries:
        initial = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert initial.status_code == 200
    assert sum('FROM "core_folder"' in query["sql"] for query in queries) == 1
    assert len(initial.context["sidebar_folder_tree"]) == 50
    response = admin_client.get("/admin/core/snapshot/", {"folder": selected.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    visible = response.context["sidebar_folder_tree"]
    assert len(visible) == 52
    assert [folder.pk for folder in visible[-2:]] == [roots[-1].pk, selected.pk]
    assert response.context["sidebar_next"]
    assert "folder_choices" not in response.context
    assert f'value="{roots[75].pk}"'.encode() not in response.content


def test_initial_folder_sidebar_preloads_breadth_first(admin_client):
    from archivebox.core.models import Folder
    from django_smart_folders.models import CHILDREN_RULES

    existing = list(Folder.objects.all())
    roots = [Folder.objects.create(name=f"Root {i}", position=i, rules=CHILDREN_RULES) for i in range(2)]
    children = [
        Folder.objects.create(name=f"Child {i:02}", parent=roots[i % 2], position=i, rules=CHILDREN_RULES)
        for i in range(48 - len(existing))
    ]
    grandchild = Folder.objects.create(name="Grandchild", parent=children[0])
    response = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    rows = response.context["sidebar_folder_tree"]
    assert {row.pk for row in rows} == {row.pk for row in existing + roots + children}
    assert grandchild.pk not in {row.pk for row in rows}
    positions = {row.pk: i for i, row in enumerate(rows)}
    assert all(not row.parent_id or positions[row.parent_id] < positions[row.pk] for row in rows)
    assert all(row.sidebar_children_loaded for row in rows if row.pk in {root.pk for root in roots})
    assert not next(row for row in rows if row.pk == children[0].pk).sidebar_children_loaded


def test_preloaded_folder_children_continue_without_gaps(admin_client):
    import re

    from archivebox.core.models import Folder

    root = Folder.objects.create(name="Parent")
    children = Folder.objects.bulk_create([Folder(name=f"Child {i:03}", parent=root, position=i) for i in range(205)])
    response = admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    rows = response.context["sidebar_folder_tree"]
    seen = [str(row.pk) for row in rows if row.parent_id == root.pk]
    cursor = next(row for row in rows if row.pk == root.pk).sidebar_children_next
    assert cursor
    while cursor:
        page = admin_client.get("/admin/core/snapshot/sidebar/", {"parent": str(root.pk), "cursor": cursor}, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        seen.extend(re.findall(r'<div class="folder-row[^\"]*" data-folder-id="([^"]+)"', page.json()["html"]))
        cursor = page.json()["next"]
    assert seen == [str(child.pk) for child in children]


def test_folder_path_choices_and_admin_foreign_keys(admin_client, snapshot):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from lxml.html import fromstring
    from archivebox.core.models import Folder

    parent = Folder.objects.create(name="2026")
    child = Folder.objects.create(name="OneTab", parent=parent)
    grandchild = Folder.objects.create(name="Research", parent=child)
    other = Folder.objects.create(name="2025")
    duplicate = Folder.objects.create(name="OneTab", parent=other)
    tree = Folder.tree()
    with CaptureQueriesContext(connection) as queries:
        choices = Folder.path_choices(folder for folder in tree if folder.pk != parent.pk)
    assert len(queries) == 0
    assert dict(choices)[child.pk] == "2026 / OneTab"
    assert dict(choices)[grandchild.pk] == "2026 / OneTab / Research"
    assert dict(choices)[duplicate.pk] == "2025 / OneTab"

    snapshot.folder = child
    snapshot.save(update_fields=["folder"])
    snapshot.refresh_from_db()
    assert snapshot.folder.parent_id == child.pk
    response = admin_client.get(f"/admin/core/snapshot/{snapshot.pk}/change/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    field = response.context["adminform"].form.fields["folder"]
    folder_options = fromstring(response.content).xpath('//select[@name="folder"]/option')
    assert [(item.get("value"), item.text_content()) for item in folder_options if "selected" in item.attrib] == [
        (str(snapshot.folder_id), "2026 / OneTab / Items"),
    ]
    assert str(duplicate.pk) not in {item.get("value") for item in folder_options}
    assert field.queryset.filter(pk=child.pk).exists()
    response = admin_client.get(f"/admin/core/folder/{child.pk}/change/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    field = response.context["adminform"].form.fields["parent"]
    parent_options = fromstring(response.content).xpath('//select[@name="parent"]/option[@selected]')
    assert [(item.get("value"), item.text_content()) for item in parent_options] == [(str(parent.pk), "2026")]
    response = admin_client.get(
        "/api/v1/core/folders/autocomplete/",
        {"q": "OneTab", "exclude": str(child.pk)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert response.json()["choices"] == [{"id": str(duplicate.pk), "name": "2025 / OneTab"}]
    assert not field.queryset.filter(pk__in=[child.pk, grandchild.pk]).exists()


def test_nested_folders_filter_and_export(admin_client, admin_user):
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    parent = Folder.objects.create(name="Research")
    child = Folder.objects.create(name="Papers", parent=parent)
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshot = Snapshot.objects.create(
        url="https://example.com/paper",
        title="A paper",
        crawl=crawl,
        folder=child,
        config={"PERMISSIONS": "public"},
    )
    Snapshot.objects.create(url="https://example.com/unfiled", title="Unfiled", crawl=crawl)
    response = admin_client.get("/admin/core/snapshot/", {"folder": parent.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert list(response.context["cl"].queryset.values_list("pk", flat=True)) == [snapshot.pk]
    assert b'aria-label="Folders"' in response.content
    assert b"Research" in response.content and b"Papers" in response.content
    response = admin_client.get("/admin/core/snapshot/", {"folder": child.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert [folder.pk for folder in response.context["folder_breadcrumbs"]] == [parent.pk, child.pk]
    html = response.content.decode()
    assert 'class="library-breadcrumbs"' not in html
    assert 'class="library-context"' not in html
    assert '<span class="folder-current">Papers</span>' in html
    assert 'aria-label="Add folder in Research"' in html
    assert "Add subfolder" in html
    from html import unescape
    from urllib.parse import parse_qs, urlsplit

    response = admin_client.get(
        "/admin/core/snapshot/",
        {"folder": child.pk, "q": "A paper", "search_mode": "meta"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    menu = response.content.decode().split(f'id="folder-menu-{parent.pk}"', 1)[1].split("</div>", 1)[0]
    from archivebox.tests.export_helpers import export_action_urls

    links = export_action_urls(menu)
    assert {format for _, format in links} == {"rss", "rss_public", "csv", "jsonl", "html_zip", "wacz"}
    for url, _format in links:
        parameters = parse_qs(urlsplit(unescape(url)).query)
        if _format == "rss":
            assert "api_key" not in parameters
        elif _format == "rss_public":
            assert parameters.pop("public_only") == ["1"]
        assert parameters == {"folder": [str(parent.pk)], "q": ["A paper"], "search_mode": ["meta"]}
    response = admin_client.get("/admin/core/snapshot/export.rss", {"folder": parent.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response["Content-Type"].startswith("application/rss+xml")
    body = response_body(response)
    assert b"A paper" in body and b"Unfiled" not in body


def test_folder_cycles_rejected_and_deletion_preserves_snapshots(admin_client, admin_user):
    from django.core.exceptions import ValidationError
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    parent = Folder.objects.create(name="Research")
    child = Folder.objects.create(name="Papers", parent=parent)
    parent.parent = child
    with pytest.raises(ValidationError, match="cycle"):
        parent.save()
    parent.refresh_from_db()
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshot = Snapshot.objects.create(url="https://example.com/paper", crawl=crawl, folder=child)
    child.delete()
    snapshot.refresh_from_db()
    assert snapshot.folder_id is None


def test_bulk_move_snapshots_to_folder(admin_client, admin_user):
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    folder = Folder.objects.create(name="Read later")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshot = Snapshot.objects.create(url="https://example.com/paper", crawl=crawl)
    response = admin_client.post(
        "/admin/core/snapshot/",
        {
            "action": "move_to_folder",
            "folder_destination": folder.pk,
            "_selected_action": str(snapshot.pk),
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    snapshot.refresh_from_db()
    assert snapshot.folder_id == folder.pk


def test_public_only_folder_feed_stays_public_even_with_admin_session(admin_client, admin_user):
    from xml.etree import ElementTree
    from django.test import Client
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    for permissions in ("public", "unlisted", "private"):
        Snapshot.objects.create(
            url=f"https://example.com/{permissions}",
            title=permissions,
            crawl=crawl,
            config={"PERMISSIONS": permissions},
        )
    response = Client().get("/admin/core/snapshot/export.rss", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert [item.findtext("title") for item in ElementTree.fromstring(response_body(response)).findall("./channel/item")] == ["public"]
    response = admin_client.get("/admin/core/snapshot/export.rss", {"public_only": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert [item.findtext("title") for item in ElementTree.fromstring(response_body(response)).findall("./channel/item")] == ["public"]


def test_folder_feed_search_resolves_without_browser_cache(admin_client, admin_user):
    from xml.etree import ElementTree

    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    folder = Folder.objects.create(name="RSS research")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    matching = Snapshot.objects.create(
        url="https://example.com/feed-query-match",
        title="Matching story",
        crawl=crawl,
        folder=folder,
        config={"PERMISSIONS": "public"},
    )
    Snapshot.objects.create(url="https://example.com/unrelated", title="Unrelated story", crawl=crawl, folder=folder)
    Snapshot.objects.create(url="https://example.com/feed-query-match-outside", title="Outside folder", crawl=crawl)
    response = admin_client.get(
        "/admin/core/snapshot/export.rss",
        {"folder": folder.pk, "q": "feed-query-match", "search_mode": "meta"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    items = ElementTree.fromstring(response_body(response)).findall("./channel/item")
    assert [item.findtext("title") for item in items] == [matching.title]


def test_list_rss_is_a_native_link_without_export_state(admin_client, admin_user):
    from django.apps import apps
    from urllib.parse import parse_qs, urlsplit
    from archivebox.api.auth import get_or_create_api_token
    from archivebox.api.models import APIToken

    # The Library uses the signed-in user's API token for controls unrelated to exports.
    api_token = get_or_create_api_token(admin_user)
    assert api_token is not None
    tokens_before = APIToken.objects.count()
    response = admin_client.get("/admin/core/snapshot/", {"q": "Hacker News", "search_mode": "meta"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    links = response.context["list_export_urls"]
    link = urlsplit(links["rss"])
    assert link.path == "/admin/core/snapshot/export.rss"
    assert parse_qs(link.query) == {"q": ["Hacker News"], "search_mode": ["meta"], "sort": ["-created_at,-id"]}
    assert set(links) == {"rss", "rss_public", "csv", "jsonl", "html_zip", "wacz"}
    for format, url in links.items():
        assert api_token.token not in url
        assert parse_qs(urlsplit(url).query) == {**parse_qs(link.query), **({"public_only": ["1"]} if format == "rss_public" else {})}
    assert APIToken.objects.count() == tokens_before
    assert not apps.is_installed("archivebox.feeds")


def test_native_rss_uses_current_filters_and_existing_api_auth(client, api_token, api_admin_user, django_user_model):
    from xml.etree import ElementTree
    from django.utils import timezone

    from archivebox.core.models import Folder, Snapshot, Tag
    from archivebox.crawls.models import Crawl

    parent = Folder.objects.create(name="Research")
    child = Folder.objects.create(name="News", parent=parent)
    tag = Tag.objects.create(name="RSS topic", created_by=api_admin_user)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=api_admin_user)
    first = Snapshot.objects.create(
        url="https://news.ycombinator.com/",
        title="Matching story",
        crawl=crawl,
        folder=child,
        config={"PERMISSIONS": "private"},
    )
    first.tags.add(tag)
    Snapshot.objects.create(url="https://example.com/outside", title="Matching outside", crawl=crawl)
    other = django_user_model.objects.create_user("other-rss-owner")
    other_crawl = Crawl.objects.create(urls="https://example.com/other", created_by=other)
    wrong_owner = Snapshot.objects.create(url=other_crawl.urls, title="Matching other owner", crawl=other_crawl, folder=child)
    wrong_owner.tags.add(tag)
    query = {"folder": parent.pk, "tag": tag.pk, "crawl__created_by__id__exact": api_admin_user.pk, "q": "Matching", "search_mode": "meta"}
    endpoint = "/admin/core/snapshot/export.rss"
    public_response = client.get(endpoint, query, HTTP_HOST=ADMIN_TEST_HOST)
    assert public_response.status_code == 200
    assert ElementTree.fromstring(public_response.getvalue()).findall("./channel/item") == []
    response = client.get(endpoint, query, HTTP_HOST=ADMIN_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {api_token.token}")
    assert response.status_code == 200
    assert response["Cache-Control"].find("no-store") >= 0
    assert response["Referrer-Policy"] == "no-referrer"
    items = ElementTree.fromstring(response_body(response)).findall("./channel/item")
    assert [item.findtext("guid") for item in items] == [str(first.pk)]
    second = Snapshot.objects.create(
        url="https://news.ycombinator.com/newest",
        title="Matching new story",
        crawl=crawl,
        folder=child,
        config={"PERMISSIONS": "private"},
    )
    second.tags.add(tag)
    response = client.get(endpoint, {**query, "api_key": api_token.token, "p": "999"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    body = response_body(response)
    assert api_token.token.encode() not in body
    assert {item.findtext("guid") for item in ElementTree.fromstring(body).findall("./channel/item")} == {
        str(first.pk),
        str(second.pk),
    }
    api_token.expires = timezone.now() - timedelta(seconds=1)
    api_token.save(update_fields=["expires"])
    assert client.get(endpoint, {**query, "api_key": api_token.token}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 401


def test_native_rss_rejects_writes_and_invalid_filters(admin_client):
    endpoint = "/admin/core/snapshot/export.rss"
    assert admin_client.post(endpoint, HTTP_HOST=ADMIN_TEST_HOST).status_code == 405
    assert admin_client.get(endpoint, {"not_a_snapshot_field": "x"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


def test_feed_key_does_not_inherit_browser_privileges(admin_client, admin_user, django_user_model):
    from xml.etree import ElementTree

    from archivebox.api.models import APIToken
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    user = django_user_model.objects.create_user("no-feed-permission")
    token = APIToken.objects.create(created_by=user)
    # A public index admits signed-out readers. The admin session must never
    # expand the feed returned with a non-staff key beyond that public set.
    set_machine_config(PUBLIC_INDEX=True)
    crawl = Crawl.objects.create(urls="https://archivebox.io/", created_by=admin_user)
    for url, permission in (("https://archivebox.io/", "public"), ("https://docs.archivebox.io/", "private")):
        Snapshot.objects.create(url=url, title=url, crawl=crawl, config={"PERMISSIONS": permission})
    public = admin_client.get("/admin/core/snapshot/export.rss", {"api_key": token.token}, HTTP_HOST=ADMIN_TEST_HOST)
    assert public.status_code == 200
    assert [item.findtext("title") for item in ElementTree.fromstring(response_body(public)).findall("./channel/item")] == [
        "https://archivebox.io/",
    ]

    # Private collections must deny that same key even with the admin cookie.
    set_machine_config(PUBLIC_INDEX=False)
    assert admin_client.get("/admin/core/snapshot/export.rss", {"api_key": token.token}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 401
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    response = admin_client.get("/admin/core/snapshot/export.rss", {"api_key": token.token}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 403


def test_public_feed_cannot_query_sensitive_config(client, admin_user):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl

    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    Snapshot.objects.create(url=crawl.urls, crawl=crawl, config={"PERMISSIONS": "public"})
    response = client.get("/admin/core/snapshot/export.rss", {"config__contains": "secret"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 400


@pytest.mark.parametrize("format", ["csv", "jsonl"])
def test_native_list_downloads_are_complete_and_public_only_when_requested(admin_client, api_token, api_admin_user, format):
    import csv
    import io
    import json

    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    folder = Folder.objects.create(name="Exports")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=api_admin_user)
    expected_ids = set()
    title = 'A "quoted", multiline\nUnicode café title'
    for index in range(501):
        snapshot = Snapshot.objects.create(
            url=f"https://example.com/export/{index}",
            title=title,
            crawl=crawl,
            folder=folder,
            config={"PERMISSIONS": "public", "PRIVATE_VALUE": "not-for-export"},
            notes="private notes",
        )
        expected_ids.add(str(snapshot.pk))
    private = Snapshot.objects.create(url="https://example.com/private", crawl=crawl, folder=folder, config={"PERMISSIONS": "private"})
    Snapshot.objects.create(url="https://example.com/outside", crawl=crawl, config={"PERMISSIONS": "public"})
    endpoint = f"/admin/core/snapshot/export.{format}"

    def records(response):
        assert response.status_code == 200
        assert "no-store" in response["Cache-Control"]
        assert response["Content-Disposition"] == f'attachment; filename="snapshots.{format}"'
        content = response_body(response).decode()
        assert "not-for-export" not in content and "private notes" not in content and api_token.token not in content
        return list(csv.DictReader(io.StringIO(content))) if format == "csv" else [json.loads(line) for line in content.splitlines()]

    public = records(admin_client.get(endpoint, {"folder": folder.pk, "p": 999, "public_only": "1"}, HTTP_HOST=ADMIN_TEST_HOST))
    assert {row["id"] for row in public} == expected_ids
    assert {row["title"] for row in public} == {'A "quoted", multiline Unicode café title'}
    authorized = records(admin_client.get(endpoint, {"folder": folder.pk, "api_key": api_token.token}, HTTP_HOST=ADMIN_TEST_HOST))
    assert {row["id"] for row in authorized} == expected_ids | {str(private.pk)}
    assert admin_client.get(endpoint, {"api_key": "invalid"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 401
    assert admin_client.get(endpoint, {"config__contains": "private", "public_only": "1"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400


def test_view_only_staff_cannot_move_snapshots_to_folder(client, admin_user, django_user_model):
    from django.contrib.auth.models import Permission

    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    user = django_user_model.objects.create_user("library-viewer", password="testpassword", is_staff=True)
    user.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_snapshot"))
    folder = Folder.objects.create(name="Restricted destination")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshot = Snapshot.objects.create(url="https://example.com/view-only", crawl=crawl)
    client.force_login(user)
    response = client.post(
        "/admin/core/snapshot/",
        {"action": "move_to_folder", "folder_destination": folder.pk, "_selected_action": str(snapshot.pk)},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    # With no permitted actions, Django renders the changelist without
    # processing the POST or building an action form.
    assert response.status_code == 200
    assert response.context["action_form"] is None
    assert b'value="move_to_folder"' not in response.content
    snapshot.refresh_from_db()
    assert snapshot.folder_id is None
    response = client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b'value="move_to_folder"' not in response.content
    response = client.post("/admin/core/folder/move/", {"folder_id": folder.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 403


def test_inline_folder_save_rejects_cycles(admin_client):
    from archivebox.core.models import Folder

    response = admin_client.post("/admin/core/folder/save/", {"name": "Research"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    parent = response.json()["id"]
    response = admin_client.post("/admin/core/folder/save/", {"name": "Papers", "parent": parent}, HTTP_HOST=ADMIN_TEST_HOST)
    child = response.json()["id"]
    response = admin_client.post(
        "/admin/core/folder/save/",
        {"folder_id": parent, "name": "Research", "parent": child},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 400 and "cycle" in response.json()["error"]
    assert Folder.objects.get(pk=parent).parent_id is None


def test_inline_folder_save_validates_normalized_name(admin_client):
    from archivebox.core.models import Folder

    before = list(Folder.objects.values_list("name", "rules"))
    response = admin_client.post("/admin/core/folder/save/", {"name": "<b></b>"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 400
    assert "name" in response.json()["error"].lower()
    assert list(Folder.objects.values_list("name", "rules")) == before
    response = admin_client.post("/admin/core/folder/save/", {"name": "  <b>Reading list</b>  "}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json()["name"] == "Reading list"
    assert Folder.objects.get(pk=response.json()["id"]).name == "Reading list"


def test_inline_folder_rename_updates_only_name_and_respects_permissions(admin_client, django_user_model):
    from django.contrib.auth.models import Permission
    from django.test import Client

    from archivebox.core.models import Folder

    parent = Folder.objects.create(name="Collection")
    rules = {"field": "title", "lookup": "icontains", "value": "notes"}
    child = Folder.objects.create(name="Reading", parent=parent, position=9, rules=rules)
    Folder.objects.create(name="Occupied", parent=parent)
    url = "/admin/core/folder/save/"
    data = {"folder_id": child.pk, "rename": "1"}
    staff = django_user_model.objects.create_user(username="folder-read", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_folder"))
    client = Client()
    client.force_login(staff)
    assert client.post(url, {**data, "name": "Blocked"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
    for invalid in ("<b></b>", "Occupied", "z" * 101):
        assert admin_client.post(url, {**data, "name": invalid}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    assert Folder.objects.get(pk=child.pk).name == "Reading"
    response = admin_client.post(url, {**data, "name": "📚 <b>Notes</b>", "parent": "", "rules": ""}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert response.json() == {"name": "📚 Notes", "path_label": "Collection / 📚 Notes", "display": ["📚", "Notes"]}
    child.refresh_from_db()
    assert (child.name, child.parent_id, child.position, child.rules) == ("📚 Notes", parent.pk, 9, rules)
    named_reference = Folder.objects.create(name="No cycle", rules={"query": "folder:Alias"})
    response = admin_client.post(url, {"folder_id": named_reference.pk, "name": "Alias", "rename": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 400 and "cycle" in response.json()["error"]
    named_reference.refresh_from_db()
    assert named_reference.name == "No cycle"


@pytest.mark.django_db(transaction=True)
def test_public_folder_browser_keeps_navigation_readonly(live_server, admin_user, browser_runtime):
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from urllib.parse import urlsplit

    port = urlsplit(live_server.url).port
    set_machine_config(BASE_URL=f"http://archivebox.localhost:{port}", PUBLIC_INDEX=True)
    folder = Folder.objects.create(name="Published research")
    other = Folder.objects.create(name="Other reading")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshot = Snapshot.objects.create(
        url="https://example.com/paper",
        title="Public paper",
        crawl=crawl,
        folder=folder,
        permissions="public",
    )
    Snapshot.objects.create(url="https://example.com/other", title="Other paper", crawl=crawl, folder=other, permissions="public")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        response = page.goto(f"http://archivebox.localhost:{port}/public/?folder={folder.pk}")
        assert response is not None
        assert response.status == 200
        expect(page.locator(".snapshot-title")).to_have_text([snapshot.title])
        expect(page.locator(".folder-new,.folder-edit,.folder-drop-target,#folder-dialog,[draggable=true]")).to_have_count(0)
        page.get_by_role("button", name="Find a folder", exact=True).click()
        page.get_by_role("searchbox", name="Find a folder").fill(folder.name)
        expect(page.locator(f'[data-folder-id="{folder.pk}"]')).to_be_visible()
        expect(page.locator(f'[data-folder-id="{other.pk}"]')).not_to_be_visible()
        page.locator(f'[data-folder-id="{folder.pk}"]').hover()
        page.get_by_role("button", name=f"Actions for {folder.name}", exact=True).click()
        menu = page.locator(f"#folder-menu-{folder.pk}")
        expect(menu).to_be_visible()
        assert menu.locator("a[data-export-format]").count() > 0
        expect(menu.get_by_role("button")).to_have_count(0)
        assert not errors
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["table", "grid"])
def test_browser_drag_single_and_checked_snapshots(live_server, admin_user, browser_runtime, view):
    from django.core import signing
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from urllib.parse import urlsplit

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    parent = Folder.objects.create(name="Research")
    child = Folder.objects.create(name="Papers", parent=parent)
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshots = [Snapshot.objects.create(url=f"https://example.com/{i}", title=f"Capture {i}", crawl=crawl) for i in range(3)]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        if view == "grid":
            page.goto(f"{admin_url}/admin/core/snapshot/grid/")
        row_selector, drag_selector = (".cards .card", ".card-title") if view == "grid" else ("#result_list tbody tr", ".field-title_str")
        source = page.locator(row_selector).filter(has_text="Capture 0")
        expect(source).to_have_attribute("draggable", "true")
        page.get_by_role("button", name="Expand Research", exact=True).click()
        source.locator(drag_selector).drag_to(page.locator(f'.folder-row[data-folder-id="{child.pk}"]'))
        expect(page.locator(".messagelist")).to_contain_text("Moved 1 snapshot(s) to Papers")
        for snapshot in snapshots[1:]:
            page.locator(f'input.action-select[value="{snapshot.pk}"]').check()
        page.locator(row_selector).filter(has_text="Capture 1").locator(drag_selector).drag_to(
            page.locator(f'.folder-row[data-folder-id="{parent.pk}"]'),
        )
        expect(page.locator(".messagelist")).to_contain_text("Moved 2 snapshot(s) to Research")
        child_row = page.locator(f'.folder-row[data-folder-id="{child.pk}"]')
        # The first progress response can reveal a strip taller than a
        # sidebar row. Let it settle before placing the pointer on the row
        # so the hover actions stay under the pointer until the click.
        expect(page.locator("#metric-status[aria-label]")).to_have_count(1)
        child_row.hover()
        child_row.get_by_role("button", name="Actions for Papers", exact=True).click()
        expect(child_row.get_by_role("menuitem", name="Edit Rules", exact=True)).to_have_count(0)
        child_row.get_by_role("menuitem", name="Rename", exact=True).click()
        child_name = child_row.get_by_role("textbox", name="Folder name")
        expect(child_name).to_be_focused()
        child_name.fill("Papers archive")
        child_name.press("Enter")
        expect(child_row.get_by_role("link", name="Papers archive", exact=True)).to_be_visible()
        expect(child_row).to_have_attribute("draggable", "true")
        page.locator(f'.folder-row[data-folder-id="{parent.pk}"]').hover()
        page.get_by_role("button", name="Actions for Research", exact=True).click()
        menu = page.locator(f"#folder-menu-{parent.pk}")
        expect(menu).to_be_visible()
        expect(menu.get_by_role("menuitem", name="Rename", exact=True)).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(menu.get_by_role("menuitem", name="Edit Rules", exact=True)).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(menu.get_by_role("menuitem", name="Move...", exact=True)).to_be_focused()
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        page.get_by_role("button", name="Actions for Research", exact=True).click()
        menu.get_by_role("menuitem", name="Rename", exact=True).click()
        inline_name = page.get_by_role("textbox", name="Folder name")
        expect(inline_name).to_have_value("Research")
        inline_name.press("Escape")
        page.get_by_role("button", name="Actions for Research", exact=True).click()
        menu.get_by_role("menuitem", name="Add subfolder", exact=True).click()
        expect(page.locator("#folder-parent")).to_have_value(str(parent.pk))
        navigation_start = page.evaluate("performance.timeOrigin")
        page.locator("#folder-name").fill("Design inspiration")
        save_started = page.evaluate("performance.now()")
        page.get_by_role("button", name="Save folder", exact=True).click()
        expect(page.locator(".folder-tree")).to_contain_text("Design inspiration")
        expect(page.locator("#folder-dialog")).not_to_be_visible()
        assert page.evaluate("performance.timeOrigin") == navigation_start
        print(
            "folder create timings",
            page.evaluate(
                """started => ({
            visibleMs: performance.now() - started,
            requestMs: performance.getEntriesByType('resource').filter(entry => entry.name.includes('/core/folder/save/')).at(-1).duration,
        })""",
                save_started,
            ),
        )
        expect(page.get_by_role("button", name="Add folder in Research", exact=True)).to_be_visible()
        page.get_by_role("button", name="Find a folder", exact=True).click()
        page.get_by_role("searchbox", name="Find a folder").fill("Design")
        expect(page.locator(f'.folder-row[data-folder-id="{child.pk}"]')).to_be_hidden()
        expect(page.locator(f'.folder-row[data-folder-id="{parent.pk}"]')).to_be_visible()
        expect(page.locator(".folder-tree")).to_contain_text("Design inspiration")
        with page.expect_response(
            lambda response: urlsplit(response.url).path.endswith("/sidebar/") and "sidebar_q=" in urlsplit(response.url).query.split("&"),
        ) as reset:
            page.keyboard.press("Escape")
        assert reset.value.ok
        expect(page.get_by_role("button", name="Collapse Research", exact=True)).to_be_visible()
        expect(page.locator(f'.folder-row[data-folder-id="{child.pk}"]')).to_be_visible()
        page.locator(f'.folder-row[data-folder-id="{child.pk}"] .folder-link').drag_to(
            page.locator("#folder-sidebar").get_by_role("link", name="Folders", exact=True),
        )
        expect(page.locator(f'.folder-row[data-folder-id="{child.pk}"]')).to_have_attribute("data-parent-id", "")
        page.locator(f'.folder-row[data-folder-id="{parent.pk}"]').hover()
        page.get_by_role("button", name="Actions for Research", exact=True).click()
        # The sidebar checks for matching snapshots only after the user requests deletion.
        menu.get_by_role("menuitem", name="Delete…", exact=True).click()
        menu.get_by_role("menuitem", name="Delete snapshots", exact=True).click()
        expect(page.locator('input[name="post"][value="yes"]')).to_have_count(1)
        confirmation = page.get_by_role("main", name="Confirm snapshot deletion", exact=True)
        cancel = confirmation.get_by_role("link", name="Cancel", exact=True)
        expect(cancel).to_be_visible()
        selection = signing.loads(
            confirmation.locator('input[name="selection"]').input_value(),
            salt="archivebox.snapshot-delete-selection",
            max_age=3600,
        )
        assert set(selection["ids"]) == {str(snapshot.pk) for snapshot in snapshots[1:]}
        assert set(confirmation.locator("li").all_text_contents()) == {snapshot.url for snapshot in snapshots[1:]}
        cancel.click()
        expect(page.locator("#changelist-form")).to_be_visible()
        browser.close()
    for snapshot in snapshots:
        snapshot.refresh_from_db()
        assert snapshot.status == Snapshot.INITIAL_STATE
    assert snapshots[0].folder_id == child.pk
    items = parent.children.get(name="Items")
    assert {snapshot.folder_id for snapshot in snapshots[1:]} == {items.pk}
    assert Folder.objects.get(name="Design inspiration").parent_id == parent.pk


def test_folder_reparent_reorder_and_cycle_protection(admin_client):
    from archivebox.core.models import Folder

    defaults = list(Folder.objects.filter(parent=None).values_list("pk", flat=True))
    first = Folder.objects.create(name="First")
    last = Folder.objects.create(name="Last")
    child = Folder.objects.create(name="Child", parent=first)
    response = admin_client.post(
        "/admin/core/folder/move/",
        {"folder_id": last.pk, "target_id": first.pk, "placement": "before"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert list(Folder.objects.filter(parent=None).values_list("pk", flat=True)) == [
        last.pk,
        first.pk,
        *defaults,
    ]
    response = admin_client.post("/admin/core/folder/move/", {"folder_id": first.pk, "target_id": child.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 400 and "cycle" in response.json()["error"]
    response = admin_client.post("/admin/core/folder/move/", {"folder_id": child.pk, "target_id": last.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    child.refresh_from_db()
    assert child.parent_id == last.pk


def test_folder_tree_labels_without_snapshot_counts(admin_user):
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    defaults = [folder.path_label for folder in Folder.tree()]
    parent = Folder.objects.create(name="Research")
    child = Folder.objects.create(name="Papers", parent=parent)
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    Snapshot.objects.create(url="https://example.com/paper", folder=child, crawl=crawl)
    tree = Folder.tree()
    assert [folder.path_label for folder in tree] == ["Research", "Research / Papers", *defaults]
    assert all(not hasattr(folder, "snapshot_count") for folder in tree)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["table", "grid"])
def test_browser_folder_reordering_and_nesting(live_server, admin_user, browser_runtime, view):
    import re
    from concurrent.futures import ThreadPoolExecutor

    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import Folder
    from urllib.parse import urlsplit

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    # Exercise precise adjacent drag positions with only Inbox preceding the test rows.
    Folder.objects.exclude(name="📥 Inbox").delete()
    first = Folder.objects.create(name="First", position=1)
    second = Folder.objects.create(name="Second", position=2)
    smart = Folder.objects.create(name="Smart", position=3, rules={"field": "url", "lookup": "icontains", "value": "news"})
    child = Folder.objects.create(name="Child", parent=first, position=0)
    sibling = Folder.objects.create(name="Sibling", parent=first, position=1)
    inbox = Folder.objects.filter(name="📥 Inbox").first()
    roots = [inbox] if inbox else []
    with ThreadPoolExecutor(max_workers=1) as db, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        if view == "grid":
            page.goto(f"{admin_url}/admin/core/snapshot/grid/")

        def row(folder):
            return page.locator(f'.folder-row[data-folder-id="{folder.pk}"]')

        def reveal(folder):
            records = db.submit(lambda: dict(Folder.objects.values_list("pk", "parent_id"))).result()
            ids, parent_id = [], records[folder.pk]
            while parent_id:
                ids.append(parent_id)
                parent_id = records[parent_id]
            for branch_id in reversed(ids):
                toggle = page.locator(f'.folder-row[data-folder-id="{branch_id}"] .folder-toggle')
                expect(toggle).to_be_visible()
                if toggle.get_attribute("aria-expanded") == "false":
                    toggle.click()
            expect(row(folder)).to_be_visible()

        def drag(source, target, placement):
            reveal(source)
            reveal(target)
            box = row(target).bounding_box()
            assert box is not None
            y = {"before": 2, "inside": box["height"] / 2, "after": box["height"] - 2}[placement]
            with page.expect_navigation():
                row(source).locator(".folder-link").drag_to(row(target), target_position={"x": 80, "y": y})
            reveal(source)
            expect(row(source)).to_have_attribute(
                "data-parent-id",
                db.submit(lambda: str(Folder.objects.get(pk=source.pk).parent_id or "")).result(),
            )

        def order(parent, expected):
            for folder in expected:
                reveal(folder)
            assert db.submit(lambda: list(Folder.objects.filter(parent=parent).values_list("pk", flat=True))).result() == [
                f.pk for f in expected
            ]
            expect(
                page.locator(f'.folder-row[data-parent-id="{parent.pk if parent else ""}"] .folder-link>span:not(.folder-title-emoji)'),
            ).to_have_text(
                [f.name.removeprefix("📥 ") for f in expected],
            )

        drag(smart, first, "before")
        order(None, roots + [smart, first, second])
        drag(smart, second, "after")
        order(None, roots + [first, second, smart])
        drag(sibling, child, "before")
        order(first, [sibling, child])
        drag(sibling, child, "after")
        order(first, [child, sibling])
        drag(second, child, "inside")
        order(child, [second])
        drag(smart, second, "before")
        order(child, [smart, second])
        drag(smart, first, "after")
        order(None, roots + [first, smart])
        reveal(second)
        with page.expect_navigation():
            row(second).locator(".folder-link").drag_to(page.locator("#folder-sidebar").get_by_role("link", name="Folders", exact=True))
        order(None, roots + [first, smart, second])
        drag(smart, child, "inside")
        order(child, [smart])
        drag(second, smart, "inside")
        assert db.submit(lambda: Folder.objects.get(parent=smart, name="Items").rules).result() == smart.rules
        reveal(smart)
        with page.expect_navigation():
            row(smart).locator(".folder-link").drag_to(page.locator("#folder-sidebar").get_by_role("link", name="Folders", exact=True))
        reveal(second)
        expect(row(second)).to_have_attribute("data-parent-id", str(smart.pk))
        with page.expect_navigation():
            row(second).locator(".folder-link").drag_to(page.locator("#folder-sidebar").get_by_role("link", name="Folders", exact=True))
        # Reordering preserves the expanded branch across its reload. Close it
        # explicitly before exercising dwell-to-expand on a collapsed folder.
        expect(row(first).locator(".folder-toggle")).to_have_attribute("aria-expanded", "true")
        row(first).locator(".folder-toggle").click()
        expect(row(first).locator(".folder-toggle")).to_have_attribute("aria-expanded", "false")
        expect(row(child)).to_be_hidden()
        source = row(second).locator(".folder-link").bounding_box()
        target = row(first).bounding_box()
        assert source is not None
        page.mouse.move(source["x"] + 45, source["y"] + source["height"] / 2)
        page.mouse.down()
        assert target is not None
        page.mouse.move(target["x"] + 80, target["y"] + target["height"] / 2, steps=12)
        page.mouse.move(target["x"] + 81, target["y"] + target["height"] / 2)
        expect(row(first)).to_have_class(re.compile("drop-active"))
        expect(row(child)).to_be_visible()
        with page.expect_navigation():
            page.mouse.up()
        order(first, [child, sibling, second])
        expect(row(second)).to_be_visible()
        expect(row(child)).to_be_visible()
        # The UI must reject a parent dropped into its own subtree, without a request.
        invalid_moves = []
        page.on("request", lambda request: invalid_moves.append(request.url) if request.url.endswith("/folder/move/") else None)
        source = row(first).locator(".folder-link").bounding_box()
        target = row(child).bounding_box()
        assert source is not None
        page.mouse.move(source["x"] + 45, source["y"] + source["height"] / 2)
        page.mouse.down()
        assert target is not None
        page.mouse.move(target["x"] + 80, target["y"] + target["height"] / 2, steps=12)
        page.mouse.move(target["x"] + 81, target["y"] + target["height"] / 2)
        expect(row(child)).not_to_have_class(re.compile("drop-active"))
        page.mouse.up()
        expect(page.locator(".folder-drop-status")).to_be_empty()
        assert invalid_moves == []
        browser.close()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("view", ["table", "grid"])
def test_browser_snapshot_drop_on_smart_folder_clears_assignment(live_server, admin_user, browser_runtime, view):
    from playwright.sync_api import sync_playwright, expect
    from urllib.parse import urlsplit
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    source = Folder.objects.create(name="Saved")
    target = Folder.objects.create(name="News", rules={"field": "title", "lookup": "icontains", "value": "news"})
    unassigned, _ = Folder.objects.get_or_create(
        name="📥 Inbox",
        defaults={"rules": {"op": "NOT", "rules": [{"field": "folder", "lookup": "in_folder", "value": "*"}]}},
    )
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    snapshots = [
        Snapshot.objects.create(url=f"https://news.ycombinator.com/item?id={i}", title=title, crawl=crawl, folder=source)
        for i, title in enumerate(["News story", "Other story", "Another story", "Leave saved"])
    ]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        suffix = "grid/" if view == "grid" else ""
        page.goto(f"{admin_url}/admin/core/snapshot/{suffix}?folder={source.pk}")
        row_selector, drag_selector = (".cards .card", ".card-title") if view == "grid" else ("#result_list tbody tr", ".field-title_str")

        def capture(snapshot):
            return page.locator(row_selector).filter(has=page.locator(f'input.action-select[value="{snapshot.pk}"]'))

        with page.expect_navigation():
            capture(snapshots[0]).locator(drag_selector).drag_to(page.locator(f'.folder-row[data-folder-id="{target.pk}"]'))
        expect(page.locator(".messagelist")).to_contain_text("Moved 1 snapshot(s) to No folder")
        expect(capture(snapshots[0])).to_have_count(0)
        for snapshot in snapshots[1:3]:
            page.locator(f'input.action-select[value="{snapshot.pk}"]').check()
        with page.expect_navigation():
            capture(snapshots[1]).locator(drag_selector).drag_to(page.locator(f'.folder-row[data-folder-id="{target.pk}"]'))
        expect(page.locator(".messagelist")).to_contain_text("Moved 2 snapshot(s) to No folder")
        expect(page.locator(row_selector)).to_have_count(1)
        page.locator(f'.folder-row[data-folder-id="{unassigned.pk}"] .folder-link').click()
        for snapshot in snapshots[:3]:
            expect(capture(snapshot)).to_be_visible()
        page.locator(f'.folder-row[data-folder-id="{target.pk}"] .folder-link').click()
        expect(capture(snapshots[0])).to_be_visible()
        expect(capture(snapshots[1])).to_have_count(0)
        browser.close()
    assert list(Snapshot.objects.filter(folder=source).values_list("pk", flat=True)) == [snapshots[3].pk]
    assert set(Snapshot.objects.filter(folder=None).values_list("pk", flat=True)) == {s.pk for s in snapshots[:3]}
    target.refresh_from_db()
    assert target.rules == {"field": "title", "lookup": "icontains", "value": "news"}
    assert not target.children.exists()


@pytest.mark.django_db(transaction=True)
def test_browser_drag_checked_preview_after_streamed_search(live_server, admin_user, browser_runtime):
    from pathlib import Path
    from urllib.parse import urlsplit
    from playwright.sync_api import sync_playwright, expect
    from archivebox.core.models import ArchiveResult, Folder, Snapshot
    from archivebox.crawls.models import Crawl

    set_machine_config(BASE_URL=f"http://archivebox.localhost:{urlsplit(live_server.url).port}")
    destination = Folder.objects.create(name="Drag destination")
    crawl = Crawl.objects.create(urls="https://example.com", created_by=admin_user)
    snapshots = [
        Snapshot.objects.create(url=f"https://example.com/streamdrag/{i}", title=f"Streamdrag capture {i}", crawl=crawl) for i in range(2)
    ]
    png = (Path(__file__).parents[1] / "templates/static/archive.png").read_bytes()
    for snapshot in snapshots:
        path = Path(snapshot.output_dir) / "screenshot/screenshot.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png)
        ArchiveResult.objects.create(
            snapshot=snapshot,
            plugin="screenshot",
            status="succeeded",
            output_str="screenshot/screenshot.png",
            output_files={"screenshot.png": {"size": len(png), "mimetype": "image/png"}},
            output_size=len(png),
        )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(browser_runtime["chrome_binary"]), args=browser_runtime["chrome_args"])
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        admin_url = live_server.url.replace("localhost", "admin.archivebox.localhost")
        page.goto(f"{admin_url}/admin/login/?next=/admin/core/snapshot/")
        page.locator('[name="username"]').fill(admin_user.username)
        page.locator('[name="password"]').fill("testpassword")
        page.get_by_role("button", name="Log in", exact=True).click()
        page.get_by_role("combobox", name="Search snapshots").fill("meta:streamdrag")
        page.locator('#changelist-search [role="combobox"]').press("Enter")
        rows = page.locator("#result_list tbody tr")
        expect(rows).to_have_count(2)
        expect(page.locator("#changelist-search")).not_to_have_attribute("aria-busy", "true")
        expect(rows.first).to_have_attribute("draggable", "true")
        for snapshot in snapshots:
            page.locator(f'input.action-select[value="{snapshot.pk}"]').check()
        image = rows.first.locator(".field-preview_icon img.screenshot-thumbnail")
        expect(image).to_be_visible()
        assert rows.first.locator(".field-preview_icon > a").get_attribute("draggable") == "false"
        rows.first.locator(".field-preview_icon").drag_to(page.locator(f'.folder-row[data-folder-id="{destination.pk}"]'))
        expect(page.locator(".messagelist")).to_contain_text("Moved 2 snapshot(s) to Drag destination")
        browser.close()
    assert set(Snapshot.objects.filter(pk__in=[snapshot.pk for snapshot in snapshots]).values_list("folder_id", flat=True)) == {
        destination.pk,
    }
