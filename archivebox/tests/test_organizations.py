import pytest
from django.contrib.auth.models import Permission, User
from django.test import Client

from archivebox.core.models import ArchiveResult, Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, WEB_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


def membership_data(org, user, permissions, remove=False):
    member = org.memberships.filter(user=user).first()
    return {
        "memberships-TOTAL_FORMS": 1,
        "memberships-INITIAL_FORMS": int(member is not None),
        "memberships-0-id": member.pk if member else "",
        "memberships-0-user": user.pk,
        "memberships-0-permissions": permissions,
        "memberships-0-DELETE": "on" if remove else "",
        "_continue": "Save",
    }


def test_organization_membership_and_transfers(admin_client, admin_user):
    client = Client()
    set_machine_config(PUBLIC_INDEX=True)
    member = User.objects.create_user("grace", password="library-password")
    editor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert editor.login(username=member.username, password="library-password")
    from archivebox.core.models import Organization

    home = "/admin/core/organization/add/"
    data = {"name": "history", "owner": admin_user.pk, "memberships-TOTAL_FORMS": 0, "memberships-INITIAL_FORMS": 0, "_continue": "Save"}
    assert "/admin/login/" in editor.post(home, data).url
    assert not Organization.objects.exists()
    invalid = admin_client.post(home, {**data, "owner": member.pk}, HTTP_HOST=ADMIN_TEST_HOST)
    assert "owner" in invalid.context["adminform"].form.errors
    response = admin_client.post(home, data, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    org = Organization.objects.get(name="history")
    assert org.owner == admin_user
    members = response.url
    assert "/admin/login/" in editor.get(members).url
    url = "https://www.computerhistory.org/"
    crawl = Crawl.objects.create(created_by=admin_user, urls=url)
    snapshot = Snapshot.objects.create(crawl=crawl, title="History", url=url, config={"PERMISSIONS": "private"})
    sibling = Snapshot.objects.create(crawl=crawl, url=url + "collections/", config={"PERMISSIONS": "private"})
    path = snapshot.archive_path_from_db
    folder = Folder.objects.create(name="Computing", created_by=admin_user, permissions="private")
    edit = f"/admin/core/snapshot/{snapshot.pk}/set-permissions/"
    folder_edit = f"/admin/core/folder/{folder.pk}/set-permissions/"
    data = {"owner": f"org:{org.pk}"}
    for link in [edit, folder_edit]:
        assert admin_client.post(link, data, HTTP_HOST=ADMIN_TEST_HOST).json() == data
        assert admin_client.get(link, HTTP_HOST=ADMIN_TEST_HOST).json()["owner"] == data["owner"]
    assert not editor.get("/public/").context["object_list"]
    assert editor.get("/public/", {"folder": folder.pk}).status_code == 404
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404

    def access(*codes):
        permissions = list(Permission.objects.filter(content_type__app_label="core", codename__in=codes).values_list("pk", flat=True))
        return admin_client.post(
            members,
            membership_data(org, member, permissions),
            HTTP_HOST=ADMIN_TEST_HOST,
        )

    assert access("view_snapshot", "view_folder").status_code == 302
    assert editor.get("/public/").context["object_list"] == [snapshot]
    assert editor.get("/public/", {"folder": folder.pk}).status_code == 200
    assert "/admin/login/" in editor.get(edit).url
    removal = membership_data(org, member, [], remove=True)
    assert "/admin/login/" in editor.post(members, removal).url
    assert access("view_snapshot", "change_snapshot", "view_folder", "change_folder").status_code == 302
    assert edit.encode() not in editor.get("/public/").content
    assert "/admin/login/" in editor.post(edit, {"permissions": "public"}).url
    assert "/admin/login/" in editor.post(folder_edit, {"permissions": "public"}).url
    assert admin_client.post(folder_edit, {"permissions": "unlisted"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    assert admin_client.post(folder_edit, {"permissions": "public"}, HTTP_HOST=ADMIN_TEST_HOST).json()["permissions"] == "public"
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 200
    assert not member.get_all_permissions()
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    assert editor.post(edit, {"permissions": "unlisted"}).status_code == 403
    member.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="change_snapshot"))
    assert editor.post(edit, {"permissions": "unlisted"}).json()["permissions"] == "unlisted"
    assert editor.post(edit, {"owner": f"user:{member.pk}"}).status_code == 403
    assert admin_client.post(members, removal, HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert not org.memberships.exists()
    assert editor.post(edit, {"permissions": "public"}).status_code == 403
    member.is_staff = False
    member.save(update_fields=["is_staff"])
    assert editor.get("/public/").context["object_list"] == []
    target = {"owner": f"user:{member.pk}"}
    assert admin_client.post(edit, target, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    assert admin_client.post(edit, target, HTTP_HOST=ADMIN_TEST_HOST).json() == target
    snapshot.refresh_from_db()
    assert snapshot.owner == member and snapshot.organization_id is None
    assert snapshot.title == "History" and snapshot.archive_path_from_db == path
    assert sibling.crawl.created_by == snapshot.crawl.created_by == admin_user
    member.user_permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_snapshot"))
    assert editor.get(f"/admin/core/snapshot/{snapshot.pk}/change/").status_code == 200


def test_multiple_organizations_keep_grants_separate():
    from archivebox.api.models import APIToken
    from archivebox.core.models import Organization
    from archivebox.tests.conftest import API_TEST_HOST

    alice = User.objects.create_user("alice", password="long-archive-pass", is_staff=True)
    bob = User.objects.create_user("bob", password="second-archive-pass")
    permissions = Permission.objects.filter(content_type__app_label="core")
    view = permissions.get(codename="view_snapshot")
    change = permissions.get(codename="change_snapshot")
    alice.user_permissions.add(
        view,
        change,
        *permissions.filter(
            codename__in=[
                "add_organization",
                "change_organization",
                "add_organizationmembership",
                "change_organizationmembership",
                "delete_organizationmembership",
            ],
        ),
    )
    key = APIToken.objects.create(created_by=alice, restricted=True)
    key.permissions.add(view, change)
    token = Client(HTTP_HOST=API_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {key.token}")
    creator = Client(HTTP_HOST=ADMIN_TEST_HOST)
    reader = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert creator.login(username="alice", password="long-archive-pass")
    assert reader.login(username="bob", password="second-archive-pass")

    def create(name):
        return creator.post(
            "/admin/core/organization/add/",
            {
                "name": name,
                "owner": alice.pk,
                "memberships-TOTAL_FORMS": 0,
                "memberships-INITIAL_FORMS": 0,
                "_continue": "Save",
            },
        )

    first = create("museums").url
    second = create("parks").url
    assert first != second
    for name in ("museums", "MUSEUMS", "bob"):
        assert create(name).context["adminform"].form.errors
    assert Organization.objects.count() == 2
    crawl = Crawl.objects.create(created_by=alice, urls="https://www.nps.gov/")
    private = [
        Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": "private"})
        for url in ("https://www.si.edu/", "https://www.nps.gov/", "https://www.loc.gov/")
    ]
    edits = [f"/admin/core/snapshot/{s.pk}/set-permissions/" for s in private]
    api = f"/api/v1/core/snapshot/{private[0].pk}"
    assert token.get(api).status_code == 200
    for i, name in enumerate(["museums", "parks"]):
        org = Organization.objects.get(name=name)
        assert creator.post(edits[i], {"owner": f"org:{org.pk}"}).json()["owner"] == f"org:{org.pk}"
    assert token.get(api).status_code == 404
    assert [s["id"] for s in token.get("/api/v1/core/snapshots").json()["items"]] == [str(private[2].pk)]
    assert reader.get("/public/").context["object_list"] == []
    museums, parks = Organization.objects.order_by("name")
    for url, org, grants in [(first, museums, [view.pk, change.pk]), (second, parks, [view.pk])]:
        assert creator.post(url, membership_data(org, bob, grants)).status_code == 302
    assert set(reader.get("/public/").context["object_list"]) == set(private[:2])
    form = creator.get(first).context["inline_admin_formsets"][0].formset.forms[0]
    assert set(form["permissions"].value()) == {view.pk, change.pk}
    for edit in edits:
        assert "/admin/login/" in reader.get(edit).url
    replay = "/admin/core/snapshot/replay-auth/"
    assert reader.get(replay, {"snapshot": private[0].pk}).status_code == 302
    invalid = creator.post(first, membership_data(museums, bob, [permissions.get(codename="add_organization").pk]))
    assert invalid.context["inline_admin_formsets"][0].formset.errors
    assert creator.post(first, membership_data(museums, bob, [], remove=True)).status_code == 302
    assert reader.get(replay, {"snapshot": private[0].pk}).status_code == 404
    assert reader.get("/public/").context["object_list"] == [private[1]]
    assert creator.post(edits[0], {"owner": f"user:{alice.pk}"}).json()["owner"] == f"user:{alice.pk}"
    assert token.get(api).status_code == 200


def test_organization_ownership_and_staff_scope(admin_client, admin_user):
    from archivebox.core.models import Organization
    from archivebox.crawls.models import CrawlSchedule

    member = User.objects.create_user("curator", password="library-password", is_staff=True)
    editor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert editor.login(username=member.username, password="library-password")
    org = Organization.objects.create(name="library", owner=admin_user)
    grants = Permission.objects.filter(
        codename__in=["view_crawl", "view_crawlschedule", "view_archiveresult", "view_snapshot", "change_crawl", "change_snapshot"],
    )
    member.user_permissions.add(*grants)
    template = Crawl.objects.create(created_by=admin_user, organization=org, urls="https://www.loc.gov/")
    schedule = CrawlSchedule.objects.create(created_by=admin_user, organization=org, template=template, schedule="daily")
    crawl = schedule.enqueue()
    capture = Snapshot.objects.create(crawl=crawl, url=template.urls, config={"PERMISSIONS": "private"})
    assert crawl.organization == capture.organization == org
    result = ArchiveResult.objects.create(snapshot=capture, plugin="title", status="succeeded", output_str="Library of Congress")
    personal = Crawl.objects.create(created_by=member, urls="https://www.loc.gov/maps/")
    other = Snapshot.objects.create(crawl=personal, url=personal.urls, config={"PERMISSIONS": "private"})
    home = f"/admin/core/organization/{org.pk}/change/"
    edit = f"/admin/crawls/crawl/{crawl.pk}/set-permissions/"

    def records(model):
        response = editor.get(f"/admin/{model}/")
        assert response.status_code == 200
        return {row.pk for row in response.context["cl"].result_list}

    assert records("core/snapshot") == {other.pk}
    assert records("core/archiveresult") == set()
    assert records("crawls/crawl") == {personal.pk}
    assert records("crawls/crawlschedule") == set()
    assert editor.post(edit, {"permissions": "public"}).status_code == 403
    view = grants.filter(codename__startswith="view_")
    assert (
        admin_client.post(
            home,
            membership_data(org, member, list(view.values_list("pk", flat=True))),
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 302
    )
    assert records("core/snapshot") == {capture.pk, other.pk}
    assert records("core/archiveresult") == {result.pk}
    assert records("crawls/crawl") == {personal.pk, crawl.pk, template.pk}
    assert records("crawls/crawlschedule") == {schedule.pk}
    assert editor.post(edit, {"permissions": "public"}).status_code == 403
    assert (
        admin_client.post(
            home,
            membership_data(org, member, list(grants.values_list("pk", flat=True))),
            HTTP_HOST=ADMIN_TEST_HOST,
        ).status_code
        == 302
    )
    assert editor.post(edit, {"permissions": "public"}).status_code == 200
    assert editor.post(edit, {"permissions": "private"}).status_code == 200
    batch = {"action": "set_snapshot_permissions", "_selected_action": [str(capture.pk)], "permissions": "unlisted", "index": 0}
    assert editor.post("/admin/core/snapshot/", batch).status_code == 302
    capture.refresh_from_db()
    assert capture.permissions == "unlisted"
    assert editor.post("/admin/core/snapshot/", {**batch, "permissions": "private"}).status_code == 302
    capture.refresh_from_db()
    assert capture.permissions == "private"
    member.user_permissions.add(Permission.objects.get(codename="view_tag"))
    capture.save_tags(["Reading"])
    other.save_tags(["Reading"])
    tag_url = f"/admin/core/tag/{capture.tags.get().pk}/change/"
    assert b"View all 2 tagged snapshots" in editor.get(tag_url).content
    assert admin_client.post(home, membership_data(org, member, [], remove=True), HTTP_HOST=ADMIN_TEST_HOST).status_code == 302
    assert records("core/snapshot") == {other.pk}
    assert records("core/archiveresult") == set()
    assert records("crawls/crawl") == {personal.pk}
    page = editor.get(tag_url)
    assert b"View all 1 tagged snapshots" in page.content
    assert str(capture.pk).encode() not in page.content


def test_rule_preview_uses_the_saved_organization(admin_client, admin_user):
    from archivebox.core.models import Organization

    org = Organization.objects.create(name="library", owner=admin_user)
    url = "https://www.loc.gov/"
    crawl = Crawl.objects.create(created_by=admin_user, organization=org, urls=url)
    owned = Snapshot.objects.create(crawl=crawl, url=url)
    personal = Crawl.objects.create(created_by=admin_user, urls=url + "maps/")
    Snapshot.objects.create(crawl=personal, url=personal.urls)
    data = {
        "name": "Catalogued",
        "ref": "archivebox.core.models.Snapshot",
        "signal": "CREATE",
        "enabled": False,
        "organization_id": org.pk,
        "actions": [{"type": "add_tags", "add_tags": "Reviewed"}],
    }
    response = admin_client.post("/admin/rules/save/", data, content_type="application/json", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200, response.content
    saved = response.json()["hook"]
    assert saved["organization_id"] == org.pk
    preview = admin_client.post("/admin/rules/preview/", {"id": saved["id"]}, content_type="application/json", HTTP_HOST=ADMIN_TEST_HOST)
    assert preview.status_code == 200, preview.content
    assert [row["id"] for row in preview.json()["objects"]] == [str(owned.pk)]


def test_staff_add_to_organization_requires_add_crawl(admin_user):
    from archivebox.core.models import Organization
    from archivebox.personas.models import Persona
    from archivebox.tests.test_ui_add_view import ADD_FORM_DEFAULTS

    staff = User.objects.create_user("archivist", password="library-password", is_staff=True)
    org = Organization.objects.create(name="history", owner=admin_user)
    persona = Persona.objects.create(name="Reader", config={"PERMISSIONS": "public"})
    add = Permission.objects.get(content_type__app_label="crawls", codename="add_crawl")
    staff.user_permissions.add(add)
    member = org.memberships.create(user=staff)
    editor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    assert editor.login(username=staff.username, password="library-password")
    data = {**ADD_FORM_DEFAULTS, "url": "https://www.computerhistory.org/", "persona": persona.name, "organization": org.pk}
    response = editor.post("/add/", data)
    assert "organization" in response.context["form"].errors
    assert not Crawl.objects.filter(created_by=staff).exists()
    member.permissions.add(add)
    response = editor.post("/add/", data)
    assert response.status_code == 302
    assert Crawl.objects.get(created_by=staff).organization == org
