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
    assert library.get("/public/", {"folder": str(folder.pk)}).status_code == 404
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


def test_member_snapshot_edits_require_ownership_and_each_grant(member, library, admin_user):
    own = capture(member, "https://www.djangoproject.com/start/")
    other = capture(admin_user, "https://www.djangoproject.com/start/", "public")
    url = f"/public/snapshot/{own.pk}/"
    other_url = f"/public/snapshot/{other.pk}/"
    grant(member, "core.view_snapshot")
    data = {"title": "Django introduction", "permissions": "unlisted", "action": "save"}
    assert library.post(url, data).status_code == 403
    grant(member, "core.change_snapshot")
    assert url.encode() in library.get("/public/").content
    assert library.get(url).status_code == 200
    assert library.post(other_url, data).status_code == 404
    assert library.post(url, data).status_code == 302
    own.refresh_from_db()
    assert own.title == data["title"] and own.permissions == "unlisted"
    assert library.post(url, {"action": "delete"}).status_code == 403
    grant(member, "core.delete_snapshot")
    assert library.post(other_url, {"action": "delete"}).status_code == 404
    assert library.post(url, {"action": "delete"}).status_code == 302
    own.refresh_from_db()
    other.refresh_from_db()
    assert own.status == Snapshot.DELETING_STATE
    assert other.status != Snapshot.DELETING_STATE and other.permissions == "public"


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
