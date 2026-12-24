import pytest
from django.contrib.auth.models import Permission, User
from django.test import Client

from archivebox.core.models import Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


def test_organization_membership_and_transfers(admin_client, admin_user):
    client = Client()
    set_machine_config(PUBLIC_INDEX=True)
    member = User.objects.create_user("grace", password="library-password")
    editor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert editor.login(username=member.username, password="library-password")
    home = "/public/organizations/"
    assert editor.post(home, {"name": "history"}).status_code == 403
    response = admin_client.post(home, {"name": "history"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    from archivebox.core.models import Organization

    org = Organization.objects.get(name="history")
    assert org.owner == admin_user
    members = response.url
    assert editor.get(members).status_code == 404
    url = "https://www.computerhistory.org/"
    crawl = Crawl.objects.create(created_by=admin_user, urls=url)
    snapshot = Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "private"})
    sibling = Snapshot.objects.create(crawl=crawl, url=url + "collections/", config={"PERMISSIONS": "private"})
    path = snapshot.archive_path_from_db
    folder = Folder.objects.create(name="Computing", created_by=admin_user, permissions="private")
    edit = f"/public/snapshot/{snapshot.pk}/"
    folder_edit = f"/public/folder/{folder.pk}/"
    data = {"action": "transfer", "organization": org.pk}
    for link in [edit, folder_edit]:
        assert admin_client.post(link, data, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert not editor.get("/public/").context["object_list"]
    assert editor.get("/public/", {"folder": folder.pk}).status_code == 404
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404

    def access(*codes):
        permissions = list(Permission.objects.filter(content_type__app_label="core", codename__in=codes).values_list("pk", flat=True))
        return admin_client.post(
            members,
            {"username": member.username, "permissions": permissions, "action": "save"},
            HTTP_HOST=ADMIN_TEST_HOST,
        )

    assert access("view_snapshot", "view_folder").status_code == 302
    assert editor.get("/public/").context["object_list"] == [snapshot]
    assert editor.get("/public/", {"folder": folder.pk}).status_code == 200
    assert editor.get(edit).status_code == 403
    assert editor.post(members, {"username": member.username, "action": "remove"}).status_code == 403
    assert access("view_snapshot", "change_snapshot", "view_folder", "change_folder").status_code == 302
    assert edit.encode() in editor.get("/public/").content
    assert editor.post(edit, {"action": "save", "title": "History", "permissions": "private"}).status_code == 302
    assert editor.post(edit, {"action": "transfer", "username": member.username}).status_code == 403
    assert editor.post(folder_edit, {"action": "save", "permissions": "public"}).status_code == 302
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 200
    assert not member.get_all_permissions()
    assert admin_client.post(members, {"username": member.username, "action": "remove"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert editor.get(edit).status_code == 404
    assert editor.get("/public/").context["object_list"] == []
    assert admin_client.post(edit, {"action": "transfer", "username": member.username}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    snapshot.refresh_from_db()
    assert snapshot.owner == member and snapshot.organization_id is None
    assert snapshot.title == "History" and snapshot.archive_path_from_db == path
    assert sibling.crawl.created_by == snapshot.crawl.created_by == admin_user
    member.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_snapshot"))
    assert editor.get("/public/").context["object_list"] == [snapshot]


def test_multiple_organizations_keep_grants_separate():
    from archivebox.api.models import APIToken
    from archivebox.core.models import Organization
    from archivebox.tests.conftest import API_TEST_HOST

    alice = User.objects.create_user("alice", password="long-archive-pass")
    User.objects.create_user("bob", password="second-archive-pass")
    permissions = Permission.objects.filter(content_type__app_label="core")
    view = permissions.get(codename="view_snapshot")
    change = permissions.get(codename="change_snapshot")
    alice.user_permissions.add(view, change, permissions.get(codename="add_organization"))
    key = APIToken.objects.create(created_by=alice, restricted=True)
    key.permissions.add(view, change)
    token = Client(HTTP_HOST=API_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {key.token}")
    creator = Client(HTTP_HOST=ADMIN_TEST_HOST)
    reader = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert creator.login(username="alice", password="long-archive-pass")
    assert reader.login(username="bob", password="second-archive-pass")
    first = creator.post("/public/organizations/", {"name": "museums"}).url
    second = creator.post("/public/organizations/", {"name": "parks"}).url
    assert first != second
    for name in ("museums", "MUSEUMS", "bob"):
        assert creator.post("/public/organizations/", {"name": name}).context["form"].errors
    assert Organization.objects.count() == 2
    crawl = Crawl.objects.create(created_by=alice, urls="https://www.nps.gov/")
    private = [
        Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "private"})
        for url in ("https://www.si.edu/", "https://www.nps.gov/", "https://www.loc.gov/")
    ]
    edits = [f"/public/snapshot/{s.pk}/" for s in private]
    api = f"/api/v1/core/snapshot/{private[0].pk}"
    assert token.get(api).status_code == 200
    for i, name in enumerate(["museums", "parks"]):
        org = Organization.objects.get(name=name)
        assert creator.post(edits[i], {"action": "transfer", "organization": org.pk}).status_code == 302
    assert token.get(api).status_code == 404
    assert [s["id"] for s in token.get("/api/v1/core/snapshots").json()["items"]] == [str(private[2].pk)]
    assert reader.get("/public/").context["object_list"] == []
    for url, grants in [(first, [view.pk, change.pk]), (second, [view.pk])]:
        assert creator.post(url, {"username": "bob", "permissions": grants, "action": "save"}).status_code == 302
    assert set(reader.get("/public/").context["object_list"]) == set(private[:2])
    assert reader.get(edits[0]).status_code == 200
    form = creator.get(first, {"member": "bob"}).context["form"]
    assert set(form["permissions"].value()) == {view.pk, change.pk}
    assert reader.get(edits[1]).status_code == 403
    assert reader.get(edits[2]).status_code == 404
    replay = "/admin/core/snapshot/replay-auth/"
    assert reader.get(replay, {"snapshot": private[0].pk}).status_code == 302
    assert creator.post(first, {"username": "bob", "permissions": [permissions.get(codename="add_organization").pk]}).context["form"].errors
    assert creator.post(first, {"action": "remove", "username": "bob"}).status_code == 302
    assert reader.get(replay, {"snapshot": private[0].pk}).status_code == 404
    assert reader.get("/public/").context["object_list"] == [private[1]]
    assert creator.post(edits[0], {"action": "transfer", "username": "alice"}).status_code == 302
    assert token.get(api).status_code == 200
