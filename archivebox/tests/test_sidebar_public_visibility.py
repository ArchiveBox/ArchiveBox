"""Folder visibility follows folder permissions. Tags and domains follow listed captures."""

import pytest

from archivebox.core.models import Folder, Snapshot, Tag
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import WEB_TEST_HOST


pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("mode", ["folders", "tags", "domains"])
def test_anonymous_sidebar_uses_folder_and_snapshot_permissions(client, admin_user, settings, mode):
    settings.CONFIG = settings.CONFIG.model_copy(update={"PUBLIC_INDEX": True})
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    rows = []
    for permission, url in [
        ("public", "https://news.ycombinator.com/"),
        ("unlisted", "https://www.python.org/"),
        ("private", "https://www.djangoproject.com/"),
    ]:
        parent = Folder.objects.create(name=f"{permission} parent")
        folder = Folder.objects.create(name=f"{permission} folder", parent=parent)
        smart = Folder.objects.create(name=f"{permission} smart", rules={"field": "url", "lookup": "exact", "value": url})
        tag = Tag.objects.create(name=f"{permission} tag")
        snapshot = Snapshot.objects.create(url=url, crawl=crawl, folder=folder, config={"PERMISSIONS": permission})
        snapshot.tags.add(tag)
        rows.append((snapshot, parent, folder, smart, tag))
    Folder.objects.create(name="empty folder")
    Folder.objects.create(
        name="empty smart",
        rules={"field": "url", "lookup": "exact", "value": "https://github.com/ArchiveBox/ArchiveBox"},
    )
    Tag.objects.create(name="empty tag")
    public, parent, folder, smart, tag = rows[0]

    response = client.get("/public/", {"sidebar": mode}, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    if mode == "folders":
        assert {item.pk for item in response.context["sidebar_folder_tree"]} == set(Folder.objects.values_list("pk", flat=True))
    else:
        names = {entry["name"] for entry in response.context["sidebar_entries"]}
        assert names == ({tag.name} if mode == "tags" else {"ycombinator.com"})

    # Initial navigation, sidebar search, and lazy child expansion all use the
    # same public-only rule; an unlisted direct link must not expose its entry.
    for term in ("", "unlisted", "private", "empty"):
        data = client.get("/public/sidebar/", {"sidebar": mode, "sidebar_q": term}, HTTP_HOST=WEB_TEST_HOST)
        assert data.status_code == 200
        html = data.json()["html"]
        if mode == "folders":
            assert f"{term or 'empty'} folder" in html
            assert f"{term or 'empty'} smart" in html
        for forbidden in (
            "unlisted tag",
            "private tag",
            "empty tag",
            "python.org",
            "djangoproject.com",
        ):
            assert forbidden not in html
    if mode == "folders":
        for snapshot, visible_parent, child, *_ in rows[1:]:
            data = client.get("/public/sidebar/", {"sidebar": mode, "parent": str(visible_parent.pk)}, HTTP_HOST=WEB_TEST_HOST)
            assert child.name in data.json()["html"]

    public.config = {"PERMISSIONS": "unlisted"}
    public.save(update_fields=["config"])
    data = client.get("/public/sidebar/", {"sidebar": mode}, HTTP_HOST=WEB_TEST_HOST)
    assert data.status_code == 200
    assert ('class="folder-row' in data.json()["html"]) == (mode == "folders")
    assert 'class="library-entry' not in data.json()["html"]


@pytest.mark.parametrize("sort", ["name", "count", "newest", "size"])
def test_public_tag_sidebar_follows_queued_deletion(client, admin_user, sort):
    from archivebox.tests.test_member_permissions import capture

    snapshot = capture(admin_user, "https://github.com/RoanBrand/espix", "public")
    snapshot.save_tags(["espix"])
    params = {"sidebar": "tags", "sidebar_sort": sort}
    assert "espix" in client.get("/public/sidebar/", params, HTTP_HOST=WEB_TEST_HOST).json()["html"]
    assert Snapshot.objects.filter(pk=snapshot.pk).request_delete() == 1
    assert "espix" not in client.get("/public/sidebar/", params, HTTP_HOST=WEB_TEST_HOST).json()["html"]


@pytest.mark.parametrize("permission", ["private", "unlisted"])
def test_anonymous_sidebar_shows_public_container_with_no_visible_selected_snapshots(client, admin_user, settings, permission):
    import re

    from archivebox.core.permissions import public_snapshots_queryset

    settings.CONFIG = settings.CONFIG.model_copy(update={"PUBLIC_INDEX": True})
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    # The public row should be visible only through the limited parent in this test.
    Folder.objects.exclude(name="📥 Inbox").delete()
    parent = Folder.objects.create(name="Limited selection")
    child = Folder.objects.create(name="Captured pages", parent=parent)
    for title, url, visibility in [
        ("A", "https://news.ycombinator.com/", permission),
        ("B", "https://news.ycombinator.com/newest", "public"),
    ]:
        Snapshot.objects.create(url=url, title=title, crawl=crawl, folder=child, config={"PERMISSIONS": visibility})
    parent.refresh_from_db()
    assert parent.rules is not None
    parent.rules = {**parent.rules, "limit": 1, "sort": "title"}
    parent.save(update_fields=["rules"])
    assert not public_snapshots_queryset(Folder.select_snapshots(Snapshot.objects.all(), parent.pk)).exists()
    response = client.get("/public/", HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert {parent.pk, child.pk} <= {item.pk for item in response.context["sidebar_folder_tree"]}
    response = client.get("/public/sidebar/", {"sidebar": "folders"}, HTTP_HOST=WEB_TEST_HOST)
    assert parent.name in response.json()["html"]
    assert child.name in response.json()["html"]
    assert [item.pk for item in Folder.tree(public=True, path_pattern=re.compile(child.name))] == [child.pk]
    selected = Snapshot.objects.get(crawl=crawl, title="A")
    selected.config = {"PERMISSIONS": "public"}
    selected.save(update_fields=["config"])
    response = client.get("/public/", {"folder": str(parent.pk)}, HTTP_HOST=WEB_TEST_HOST)
    assert response.status_code == 200
    assert {item.pk for item in response.context["sidebar_folder_tree"]} == {parent.pk, child.pk, Folder.objects.get(name="📥 Inbox").pk}
    assert [item.pk for item in response.context["object_list"]] == [selected.pk]
