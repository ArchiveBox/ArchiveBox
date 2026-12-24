import pytest
from django.contrib.auth.models import Permission, User
from django.test import Client

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.fixture
def member(admin_user):
    return User.objects.create_user("audrey", password="archive-login-392")


@pytest.fixture
def library(member):
    client = Client(HTTP_HOST=ADMIN_TEST_HOST)
    response = client.post("/admin/login/", {"username": member.username, "password": "archive-login-392", "next": "/admin/"})
    assert response.status_code == 302 and response.url == "/public/"
    assert client.get("/admin/").status_code == 302
    return client


def grant(member, *names):
    for name in names:
        app, code = name.split(".")
        member.user_permissions.add(Permission.objects.get(content_type__app_label=app, codename=code))


def capture(owner, url, visibility="private"):
    crawl = Crawl.objects.create(urls=url, created_by=owner)
    return Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": visibility})


def test_member_library_and_replay_follow_live_grants(member, admin_user, library):
    set_machine_config(PUBLIC_INDEX=False, PUBLIC_ADD_VIEW=False)
    own = capture(member, "https://docs.djangoproject.com/en/stable/topics/auth/")
    other = capture(admin_user, "https://www.python.org/community/")
    public = capture(admin_user, "https://archivebox.io/", "public")
    assert library.get("/add/").status_code == 403
    assert library.get("/public/").context["object_list"] == [public]
    grant(member, "core.view_snapshot")
    for params in ({}, {"q": "https", "search_mode": "url"}):
        response = library.get("/public/", params)
        assert {row.pk for row in response.context["object_list"]} == {own.pk, public.pk}
        assert "private" in response["Cache-Control"]
    auth = "/admin/core/snapshot/replay-auth/"
    assert library.get(auth, {"snapshot": own.id}).status_code == 302
    assert library.get(auth, {"snapshot": other.id}).status_code == 404
    member.user_permissions.clear()
    assert library.get(auth, {"snapshot": own.id}).status_code == 404
    assert library.get("/public/").context["object_list"] == [public]


def test_member_autocomplete_uses_visible_snapshots(member, admin_user, library):
    from archivebox.core.models import Tag
    from archivebox.tests.conftest import API_TEST_HOST

    own = capture(member, "https://www.python.org/")
    other = capture(admin_user, "https://www.djangoproject.com/")
    from archivebox.core.models import Folder

    folder = Folder.objects.create(name="Programming guides")
    Snapshot.objects.filter(pk__in=[own.pk, other.pk]).update(folder=folder)
    assert library.get("/public/", {"folder": str(folder.pk)}).context["object_list"] == []
    tag = Tag.objects.create(name="Programming")
    own.tags.add(tag)
    other.tags.add(tag)
    url = "/api/v1/core/tags/autocomplete/?q=Program"
    assert library.get(url, HTTP_HOST=API_TEST_HOST).json()["tags"] == []
    grant(member, "core.view_snapshot")
    assert library.get(url, HTTP_HOST=API_TEST_HOST).json()["tags"] == [{"id": tag.pk, "name": tag.name, "num_snapshots": 1}]
    assert library.get("/public/", {"folder": str(folder.pk)}).context["object_list"] == [own]


def test_member_add_uses_only_public_personas(member, library):
    from archivebox.personas.models import Persona
    from archivebox.tests.test_ui_add_view import ADD_FORM_DEFAULTS

    reader = Persona.objects.create(name="Reader", config={"PERMISSIONS": "public"})
    private = Persona.objects.create(name="Personal", config={"PERMISSIONS": "private"})
    grant(member, "crawls.add_crawl", "core.view_snapshot")
    data = {**ADD_FORM_DEFAULTS, "permissions": "private", "url": "https://www.djangoproject.com/", "config": '{"TIMEOUT": 98}'}
    for name in ("", private.name):
        response = library.post("/add/", {**data, "persona": name})
        assert "persona" in response.context["form"].errors
    assert not Crawl.objects.filter(created_by=member).exists()
    response = library.post("/add/", {**data, "persona": reader.name})
    assert response.status_code == 302 and response.url == "/public/"
    crawl = Crawl.objects.get(created_by=member)
    assert crawl.permissions == "private" and crawl.persona == reader
    assert crawl.config.get("TIMEOUT") != 98


def test_public_library_has_no_management_routes(member, library):
    own = capture(member, "https://www.djangoproject.com/start/")
    grant(member, "core.view_snapshot", "core.change_snapshot", "core.delete_snapshot")
    html = library.get("/public/").content
    assert b">Manage</a>" not in html
    assert b"/public/snapshot/" not in html
    assert library.get("/public/organizations/").status_code == 404
    assert library.post("/public/organizations/", {"name": "history"}).status_code == 404
    for path in (f"/public/snapshot/{own.pk}/", f"/public/folder/{own.pk}/"):
        # ArchiveBox's username/domain catch-all still resolves these paths as replay URLs.
        assert library.get(path).resolver_match.url_name == "snapshot-path-nodate"
        assert library.post(path, {"action": "delete"}).resolver_match.url_name == "snapshot-path-nodate"
    for path in ("change", "delete", "set-permissions"):
        url = f"/admin/core/snapshot/{own.pk}/{path}/"
        result = library.post(url, {"permissions": "public"})
        assert result.status_code == 302 and "/admin/login/" in result.url
    own.refresh_from_db()
    assert own.permissions == "private" and own.status != Snapshot.DELETING_STATE


def test_staff_owner_edits_and_queues_deletion_in_admin(member, library):
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot", "core.change_snapshot", "core.delete_snapshot", "crawls.view_crawl")
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/auth/default/")
    url = "/admin/core/snapshot/"
    response = library.post(
        f"{url}{own.pk}/change/",
        {
            "url": own.url,
            "title": "Django authentication",
            "permissions_config": "private",
            "status": own.status,
            "retry_at": "",
            "bookmarked_at_0": own.bookmarked_at.date().isoformat(),
            "bookmarked_at_1": own.bookmarked_at.time().isoformat(),
            "crawl": str(own.crawl_id),
            "config": '{"PERMISSIONS": "private"}',
            "_save": "Save",
        },
    )
    assert response.status_code == 302, response.context and response.context["adminform"].form.errors
    own.refresh_from_db()
    assert own.title == "Django authentication"
    selection = {"action": "delete_selected", "_selected_action": str(own.pk)}
    assert library.post(url, selection).status_code == 200
    own.refresh_from_db()
    assert own.status != Snapshot.DELETING_STATE
    assert library.post(url, {**selection, "post": "yes"}).status_code == 302
    own.refresh_from_db()
    assert own.status == Snapshot.DELETING_STATE


def test_staff_permissions_keep_persona_and_machine_writes_with_superusers(member, admin_user):
    from archivebox.machine.models import Machine
    from archivebox.personas.models import Persona

    editor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot", "personas.add_persona", "machine.change_machine")
    assert editor.login(username=member.username, password="archive-login-392")
    assert editor.get("/admin/").status_code == 200
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/auth/default/")
    url = f"/admin/core/snapshot/{own.pk}/set-permissions/"
    assert editor.post(url, {"permissions": "unlisted"}).status_code == 403
    grant(member, "core.change_snapshot")
    assert editor.post(url, {"permissions": "unlisted"}).json()["permissions"] == "unlisted"
    own.refresh_from_db()
    assert own.permissions == "unlisted"
    assert editor.post("/admin/personas/persona/add/", {"name": "Work"}).status_code == 403
    assert not Persona.objects.filter(name="Work").exists()
    machine = Machine.current()
    config = machine.config
    assert editor.post(f"/admin/machine/machine/{machine.pk}/change/", {"config": "{}"}).status_code == 403
    machine.refresh_from_db()
    assert machine.config == config
    member.is_staff = False
    member.save(update_fields=["is_staff"])
    assert "/admin/login/" in editor.post(url, {"permissions": "public"}).url
    own.refresh_from_db()
    assert own.permissions == "unlisted"


def test_invitation_is_single_use_and_limited_to_passwordless_members(admin_client, member, admin_user):
    invited = User.objects.create_user("alex")
    page = admin_client.post(
        "/admin/auth/user/",
        {"action": "invite", "_selected_action": [invited.pk, member.pk, admin_user.pk]},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert len(page.context["links"]) == 1
    account, url = page.context["links"][0]
    assert account == invited
    visitor = Client(HTTP_HOST=ADMIN_TEST_HOST)
    confirm = visitor.get(url)
    assert confirm.status_code == 302
    password = "reading-AF2437-collection"
    response = visitor.post(confirm.url, {"new_password1": password, "new_password2": password})
    assert response.status_code == 302
    assert not visitor.get(url).context["validlink"]
    assert visitor.login(username="alex", password=password)
    invited.refresh_from_db()
    assert not invited.is_superuser and not invited.is_staff and not invited.get_all_permissions()


def test_restricted_keys_intersect_grants_and_ownership(member, admin_user):
    from archivebox.api.models import APIToken
    from archivebox.personas.models import Persona
    from archivebox.tests.conftest import API_TEST_HOST

    own = capture(member, "https://www.djangoproject.com/")
    other = capture(admin_user, "https://docs.python.org/3/")
    grant(member, "core.view_snapshot", "core.add_snapshot", "core.change_snapshot", "core.delete_snapshot")
    key = APIToken.objects.create(created_by=member, restricted=True)
    client = Client(HTTP_HOST=API_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {key.token}")
    base = "/api/v1/core/snapshot"
    url = f"{base}/{own.pk}"
    assert client.get(url).status_code == 403
    key.permissions.add(member.user_permissions.get(codename="view_snapshot"))
    from archivebox.core.models import Folder, Tag

    folder = Folder.objects.create(name="Review queue", permissions="private")
    Snapshot.objects.filter(pk=own.pk).update(folder=folder)
    own.save_tags(["reading"], created_by=member)
    own.tags.add(Tag.objects.create(name="pending", created_by=admin_user))
    other.save_tags(["unrelated"], created_by=admin_user)
    detail = client.get(url).json()
    assert detail["id"] == str(own.pk)
    assert sorted(detail["tags"]) == ["pending", "reading"]
    assert not detail["folder_name"] and not detail["folder_id"]
    assert client.get(base + "s", {"tag": "pending"}).json()["count"] == 1
    for mode, prefix in (("query", "tag:"), ("meta", "")):
        for name, count in (("reading", 1), ("pending", 1), ("unrelated", 0)):
            response = client.get(base + "s", {"search_mode": mode, "search": prefix + name})
            assert response.json()["count"] == count, response.content
    assert client.get(f"{base}/{other.pk}").status_code == 404
    listing = client.get(base + "s").json()
    assert listing["count"] == 1 and listing["items"][0]["id"] == str(own.pk)
    assert client.delete(url).status_code == 403
    member.user_permissions.remove(member.user_permissions.get(codename="view_snapshot"))
    assert client.get(url).status_code == 403
    key.permissions.set(member.user_permissions.all())
    Persona.get_or_create_named("Anonymous", defaults={"config": {"PERMISSIONS": "public"}})
    response = client.post(base + "s", {"url": other.url}, content_type="application/json")
    assert response.status_code == 200, response.content
    created = Snapshot.objects.get(pk=response.json()["id"])
    assert created.pk != other.pk and created.created_by == member
    assert client.patch(url, {"action": "pause"}, content_type="application/json").status_code == 200
    assert client.delete(f"{base}/{other.pk}").status_code == 404
    assert client.delete(url).status_code == 200
    own.refresh_from_db()
    assert own.status == Snapshot.DELETING_STATE
    key.created_by = admin_user
    key.save()
    key.permissions.add(Permission.objects.get(content_type__app_label="core", codename="view_snapshot"))
    assert client.get(f"{base}/{created.pk}").status_code == 404
    assert client.get(f"{base}/{other.pk}").json()["id"] == str(other.pk)
    assert client.post("/api/v1/auth/browser_session").status_code == 401
    assert client.get("/api/v1/machine/machines").status_code == 401
    assert client.get("/api/v1/core/snapshots/export/jsonl").status_code == 401


def test_sharing_changes_read_scope_without_transferring_ownership(member, library, admin_user, admin_client):
    from django.contrib.auth.models import Group

    team = Group.objects.create(name="Historians")
    grant(member, "core.view_snapshot")
    team.user_set.add(member)
    own = capture(admin_user, "https://www.computerhistory.org/")

    def share(users, groups):
        response = admin_client.post(
            f"/admin/core/snapshot/{own.pk}/change/",
            {
                "url": own.url,
                "title": "Computer History Museum",
                "permissions_config": "private",
                "status": own.status,
                "config": '{"PERMISSIONS": "private"}',
                "bookmarked_at_0": own.bookmarked_at.date().isoformat(),
                "bookmarked_at_1": own.bookmarked_at.time().isoformat(),
                "crawl": str(own.crawl_id),
                "shared_with": users,
                "shared_with_groups": groups,
                "_save": "Save",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302, response.context and response.context["adminform"].form.errors
        own.refresh_from_db()
        assert own.title == "Computer History Museum" and own.permissions == "private"

    share([member.pk], [team.pk])
    assert library.get("/public/").context["object_list"] == [own]
    auth = "/admin/core/snapshot/replay-auth/"
    assert library.get(auth, {"snapshot": own.pk}).status_code == 302
    share([], [team.pk])
    assert library.get(auth, {"snapshot": own.pk}).status_code == 302
    team.user_set.remove(member)
    assert library.get(auth, {"snapshot": own.pk}).status_code == 404
    assert not library.get("/public/").context["object_list"]
    share([member.pk], [])
    assert library.get(auth, {"snapshot": own.pk}).status_code == 302
    assert not own.shared_with_groups.exists()
    assert own.created_by == admin_user


def test_tag_assignment_follows_snapshot_access(member, library, client, admin_user):
    from archivebox.core.models import Tag
    from archivebox.tests.conftest import WEB_TEST_HOST, API_TEST_HOST

    set_machine_config(PUBLIC_INDEX=True)
    grant(member, "core.view_snapshot")
    own = capture(member, "https://docs.python.org/3/library/")
    other = capture(admin_user, "https://docs.djangoproject.com/")
    own.save_tags(["bookclub"], created_by=member)
    other.save_tags(["bookclub"], created_by=admin_user)
    tag = Tag.objects.get(name="bookclub")
    assert tag.snapshot_set.count() == 2
    autocomplete = "/api/v1/core/tags/autocomplete/?q=book"
    assert library.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"][0]["num_snapshots"] == 1
    for visibility, published in (("private", False), ("public", True), ("unlisted", False)):
        Snapshot.objects.filter(pk=own.pk).update(config={"PERMISSIONS": visibility})
        assert (b"bookclub" in client.get("/public/?sidebar=tags", HTTP_HOST=WEB_TEST_HOST).content) == published
        assert bool(client.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"]) == published
        for query in ("tag:bookclub", "tags__name__in:bookclub,history", "tags__name__not_in:history,travel"):
            assert library.get("/public/", {"q": query}).context["object_list"] == [own], query
            rows = client.get("/public/", {"q": query}, HTTP_HOST=WEB_TEST_HOST).context["object_list"]
            assert rows == ([own] if published else []), query
        export = client.get("/api/v1/core/snapshots/export/jsonl", HTTP_HOST=API_TEST_HOST)
        assert (b"bookclub" in b"".join(export.streaming_content)) == published
    redirect = client.get(f"/snapshot/{own.pk}/", HTTP_HOST=ADMIN_TEST_HOST)
    assert redirect.status_code == 302
    replay = client.get(redirect.url, HTTP_HOST=WEB_TEST_HOST)
    assert replay.status_code == 200 and b"bookclub" in replay.content


def test_member_folder_visibility_and_metadata(member, admin_user, library, client):
    from archivebox.core.models import Folder
    from archivebox.tests.conftest import WEB_TEST_HOST

    set_machine_config(PUBLIC_INDEX=True)
    folder = Folder.objects.create(name="Research notes", created_by=member, permissions="private")
    other = Folder.objects.create(name="Drafts", created_by=admin_user, permissions="private")
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/db/", "public")
    Snapshot.objects.filter(pk=own.pk).update(folder=folder)
    own.save_tags(["research"], created_by=member)
    assert library.get("/public/", {"folder": folder.pk}).context["object_list"] == [own]
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404
    from archivebox.tests.conftest import API_TEST_HOST

    export = library.get("/api/v1/core/snapshots/export/jsonl?public_only=1", HTTP_HOST=API_TEST_HOST)
    metadata = b"".join(export.streaming_content)
    assert b"research" in metadata and b"Research notes" not in metadata
    folder.parent = other
    folder.save()
    assert library.get("/public/", {"folder": folder.pk}).status_code == 404
