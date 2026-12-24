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
    assert library.post("/add/", {**data, "persona": reader.name}).status_code == 403
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    for name in ("", private.name):
        response = library.post("/add/", {**data, "persona": name})
        assert "persona" in response.context["form"].errors
    assert not Crawl.objects.filter(created_by=member).exists()
    response = library.post("/add/", {**data, "persona": reader.name})
    crawl = Crawl.objects.get(created_by=member)
    assert response.status_code == 302 and response.url == crawl.admin_change_url
    assert crawl.permissions == "private" and crawl.persona == reader
    assert crawl.config.get("TIMEOUT") != 98
