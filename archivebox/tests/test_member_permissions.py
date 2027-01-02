import pytest
from django.contrib.auth.models import Permission, User
from django.test import Client

from archivebox.core.models import Snapshot
from archivebox.crawls.models import Crawl
from archivebox.tests import streaming_content
from archivebox.tests.conftest import ADMIN_TEST_HOST, grant, set_machine_config

pytestmark = pytest.mark.django_db


@pytest.fixture
def member(admin_user):
    return User.objects.create_user("audrey", password="archive-login-392")


@pytest.fixture
def library(member):
    client = Client(HTTP_HOST=ADMIN_TEST_HOST)
    response = client.post("/admin/login/", {"username": member.username, "password": "archive-login-392", "next": "/admin/"})
    assert response.status_code == 302 and response["Location"] == "/public/"
    assert client.get("/admin/").status_code == 302
    return client


def capture(owner, url, visibility="private"):
    crawl = Crawl.objects.create(urls=url, created_by=owner)
    return Snapshot.objects.create(crawl=crawl, url=url, config={"PERMISSIONS": visibility})


@pytest.mark.parametrize("role", ["viewer", "editor", "owner"])
def test_crawl_visibility_requires_ownership(role, member, library, admin_user):
    from archivebox.core.models import Folder

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "crawls.view_crawl", "crawls.change_crawl")
    folder = Folder.objects.create(name="Public records", created_by=admin_user)
    (folder.shared_with if role == "viewer" else folder.editors).add(member)
    crawl = Crawl.objects.create(
        created_by=member if role == "owner" else admin_user,
        folder=folder,
        urls="https://archives.gov/",
        config={"PERMISSIONS": "private"},
    )
    snapshot = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS": "private"})
    index = library.get("/admin/crawls/crawl/")
    assert index.status_code == 200 and crawl in index.context["cl"].result_list
    url = f"/admin/crawls/crawl/{crawl.pk}/set-permissions/"
    assert (url.encode() in index.content) == (role == "owner")
    assert library.get(url).status_code == (200 if role == "owner" else 403)
    result = library.post(url, {"permissions": "public"})
    assert result.status_code == (200 if role == "owner" else 403)
    crawl.refresh_from_db()
    snapshot.refresh_from_db()
    assert crawl.permissions == snapshot.permissions == ("public" if role == "owner" else "private")


def test_member_library_and_snapshot_follow_live_grants(member, admin_user, library):
    set_machine_config(PUBLIC_INDEX=False, PUBLIC_ADD_VIEW=False)
    own = capture(member, "https://docs.djangoproject.com/en/stable/topics/auth/")
    other = capture(admin_user, "https://www.python.org/community/")
    public = capture(admin_user, "https://archivebox.io/", "public")
    assert library.get("/add/").status_code == 403
    assert library.get("/public/").context["object_list"] == [public]
    grant(member, "core.view_snapshot")
    assert library.get("/public/").context["object_list"] == [public]
    own.shared_with.add(member)
    for params in ({}, {"q": "https", "search_mode": "url"}):
        response = library.get("/public/", params)
        assert {row.pk for row in response.context["object_list"]} == {own.pk, public.pk}
        assert "private" in response["Cache-Control"]
    auth = "/admin/core/snapshot/auth/"
    assert library.get(auth, {"snapshot": own.id}).status_code == 302
    assert library.get(auth, {"snapshot": other.id}).status_code == 404
    own.shared_with.remove(member)
    assert library.get(auth, {"snapshot": own.id}).status_code == 404
    assert library.get("/public/").context["object_list"] == [public]


def test_public_rest_routes_follow_public_index(member, library, client, admin_user):
    from archivebox.api.models import APIToken
    from archivebox.tests.conftest import API_TEST_HOST
    from archivebox.tests.test_snapshot_exports import exported_ids

    set_machine_config(PUBLIC_INDEX=True)
    visible = capture(admin_user, "https://www.djangoproject.com/", "public")
    hidden = capture(admin_user, "https://docs.djangoproject.com/", "private")
    hidden.shared_with.add(member)
    grant(member, "core.view_snapshot")
    token = APIToken.objects.create(created_by=member)
    keyed = Client(HTTP_HOST=API_TEST_HOST, HTTP_X_ARCHIVEBOX_API_KEY=token.token)
    for path in ("/api/v1/core/snapshots", "/api/v1/machine/machines", "/api/v1/personas/personas"):
        assert keyed.get(path).status_code == 401
        assert library.get(path).status_code == 401
    restricted = APIToken.objects.create(created_by=admin_user, restricted=True)
    scoped = Client(HTTP_HOST=API_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {restricted.token}")
    for format in ("rss", "jsonl", "csv"):
        path = f"/api/v1/core/snapshots/export/{format}"
        assert exported_ids(client.get(path, HTTP_HOST=API_TEST_HOST), format) == {str(visible.pk)}
        assert exported_ids(library.get(path, {"public_only": "1"}), format) == {str(visible.pk)}
        for reader in (keyed, scoped):
            public = reader.get(path)
            assert public.status_code == 200
            assert exported_ids(public, format) == {str(visible.pk)}
    set_machine_config(PUBLIC_INDEX=False)
    for path in ("/api/v1/core/snapshots/export/jsonl", "/api/v1/core/snapshots/export/html_zip", "/api/v1/core/tags/autocomplete/"):
        assert client.get(path, HTTP_HOST=API_TEST_HOST).status_code == 401
        for reader in (keyed, scoped):
            assert reader.get(path).status_code == 401
        assert library.get(path, {"public_only": "1"}).status_code == 401
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    for reader in (library, keyed):
        assert reader.get("/api/v1/core/tags/autocomplete/").status_code == 200
        response = reader.get("/api/v1/core/snapshots/export/jsonl")
        assert exported_ids(response, "jsonl") == {str(visible.pk), str(hidden.pk)}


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
    own.shared_with.add(member)
    assert library.get(url, HTTP_HOST=API_TEST_HOST).json()["tags"] == []
    assert library.get("/public/", {"folder": str(folder.pk)}).context["object_list"] == [own]
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot")
    assert library.get(url, HTTP_HOST=API_TEST_HOST).json()["tags"] == [{"id": tag.pk, "name": tag.name, "num_snapshots": 1}]
    assert library.get(url + "&public_only=1", HTTP_HOST=API_TEST_HOST).json()["tags"] == []


def test_search_suggestions_follow_snapshot_grants_and_transfers(member, admin_user, library, client):
    from archivebox.tests.conftest import WEB_TEST_HOST

    set_machine_config(PUBLIC_INDEX=True)
    shared = capture(admin_user, "https://www.djangoproject.com/start/")
    hidden = capture(admin_user, "https://docs.python.org/3/", "unlisted")
    shared.save_tags(["Django"])
    hidden.save_tags(["Python"])
    shared.shared_with.add(member)
    endpoint = "/public/search-suggestions/"
    for key, expected in (("url", shared.url), ("tags", "Django"), ("domain", "www.djangoproject.com"), ("owner", admin_user.username)):
        params = {"operator": key, "search_url": "/public/"}
        assert client.get(endpoint, params, HTTP_HOST=WEB_TEST_HOST).json()["values"] == []
        response = library.get(endpoint, params)
        assert response.json()["values"] == [expected]
        assert "no-store" in response["Cache-Control"]
        shared.shared_with.remove(member)
        assert library.get(endpoint, params).json()["values"] == []
        shared.shared_with.add(member)
    params = {"operator": "tags", "search_url": "/admin/core/snapshot/"}
    assert library.get(endpoint, params).status_code == 403
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    assert library.get(endpoint, params).status_code == 403
    grant(member, "core.view_snapshot")
    assert library.get(endpoint, params).json()["values"] == ["Django"]
    Snapshot.objects.filter(pk=shared.pk).update(owner=member)
    assert library.get(endpoint, {**params, "operator": "owner"}).json()["values"] == [member.username]
    assert library.get(endpoint, {"operator": "plugins"}).json()["values"] == []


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
    set_machine_config(PERMISSIONS="private")
    form = library.get("/add/", {"persona": reader.name}).context["form"]
    assert form["permissions"].value() == "private"
    for name in ("", private.name):
        response = library.post("/add/", {**data, "persona": name})
        assert "persona" in response.context["form"].errors
    assert not Crawl.objects.filter(created_by=member).exists()
    response = library.post("/add/", {**data, "persona": reader.name})
    crawl = Crawl.objects.get(created_by=member)
    assert response.status_code == 302 and response.url == crawl.admin_change_url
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
        # ArchiveBox's username/domain catch-all still resolves these paths as snapshot URLs.
        assert library.get(path).resolver_match.url_name == "snapshot-path-nodate"
        assert library.post(path, {"action": "delete"}).resolver_match.url_name == "snapshot-path-nodate"
    for path in ("change", "delete", "set-permissions"):
        url = f"/admin/core/snapshot/{own.pk}/{path}/"
        result = library.post(url, {"permissions": "public"})
        assert result.status_code == 302 and "/admin/login/" in result.url
    own.refresh_from_db()
    assert own.permissions == "private" and own.status != Snapshot.DELETING_STATE


def test_capture_settings_require_a_superuser(member, library, admin_client):
    from archivebox.personas.models import Persona

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.change_snapshot", "core.add_snapshot", "crawls.change_crawl", "crawls.add_crawl", "personas.view_persona")
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/auth/")
    persona = Persona.objects.create(name="Reading", created_by=member, config={"PERMISSIONS": "public", "TIMEOUT": 38})
    assert library.get("/admin/core/snapshot/add/")["Location"] == "/add/"
    for path in (
        f"/admin/core/snapshot/{own.pk}/change/",
        "/admin/crawls/crawl/add/",
        f"/admin/crawls/crawl/{own.crawl_id}/change/",
        f"/admin/personas/persona/{persona.pk}/change/",
    ):
        admin_page = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert admin_page.status_code == 200, path
        assert "config" in admin_page.context["adminform"].form.fields, path
        editor_page = library.get(path)
        assert editor_page.status_code == 200, path
        form = editor_page.context["adminform"].form
        assert {"config", "url_filters"}.isdisjoint(form.fields), path
        assert b'class="field-config"' not in editor_page.content
        assert b'id="plugin-config"' not in editor_page.content
        if path.startswith("/admin/personas/"):
            assert str(persona.path).encode() in admin_page.content
            assert str(persona.path).encode() not in editor_page.content
            inspect = f"/admin/personas/persona/{persona.pk}/browser-state/"
            assert library.post(inspect, {"action": "inspect-domains"}).status_code == 403

    crawl = own.crawl
    crawl.config = {"TIMEOUT": 38, "PERMISSIONS": "private"}
    crawl.save(update_fields=["config"])
    settings = crawl.config.copy()
    response = library.post(
        f"/admin/crawls/crawl/{crawl.pk}/change/",
        {
            "urls": crawl.urls,
            "label": "Reading list",
            "max_depth": "0",
            "status": crawl.status,
            "config": '{"TIMEOUT": 60}',
            "url_filters_allowlist": "docs.djangoproject.com",
            "_save": "Save",
        },
    )
    assert response.status_code == 302, response.context and response.context["adminform"].form.errors
    crawl.refresh_from_db()
    assert crawl.label == "Reading list" and crawl.config == settings


def test_agent_requires_superuser(member, library):
    set_machine_config(OPENCODE_ENABLED=True)
    for staff in (False, True):
        member.is_staff = staff
        member.save(update_fields=["is_staff"])
        assert library.get("/admin/agent/").status_code == 403
        assert library.get("/admin/agent/opencode/global/health").status_code == 403


def test_staff_owner_edits_and_queues_deletion_in_admin(member, library):
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot", "core.change_snapshot", "core.delete_snapshot", "crawls.view_crawl")
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/auth/default/")
    own.config = {**own.config, "TIMEOUT": 38}
    own.save(update_fields=["config"])
    settings = own.config.copy()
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
            "config": '{"PERMISSIONS": "private", "TIMEOUT": 60}',
            "_save": "Save",
        },
    )
    assert response.status_code == 302, response.context and response.context["adminform"].form.errors
    own.refresh_from_db()
    assert own.title == "Django authentication"
    assert own.config == settings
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
    assert "/admin/login/" in editor.post(url, {"permissions": "public"})["Location"]
    own.refresh_from_db()
    assert own.permissions == "unlisted"


def test_invitation_after_disabling_password(admin_client, member, admin_user):
    users = "/admin/auth/user/"
    change = f"{users}{member.pk}/change/"
    password = f"{users}{member.pk}/password/"
    selection = {"action": "invite", "_selected_action": [member.pk, admin_user.pk]}
    page = admin_client.post(users, selection, HTTP_HOST=ADMIN_TEST_HOST)
    assert not page.context["links"]
    assert f'href="{password}"' in page.content.decode()
    assert f'href="{users}{admin_user.pk}/password/"' not in page.content.decode()
    member.refresh_from_db()
    assert member.check_password("archive-login-392")

    result = admin_client.post(password, {"usable_password": "false", "unset-password": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert result.status_code == 302 and result["Location"] == change
    member.refresh_from_db()
    assert not member.has_usable_password()
    editor = admin_client.get(change, HTTP_HOST=ADMIN_TEST_HOST)
    assert 'name="action" value="invite"' in editor.content.decode()
    page = admin_client.post(users, selection, HTTP_HOST=ADMIN_TEST_HOST)
    assert [account for account, url in page.context["links"]] == [member]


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
    response = visitor.post(confirm["Location"], {"new_password1": password, "new_password2": password})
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
    assert client.get(url).status_code == 401
    member.is_staff = True
    member.save(update_fields=["is_staff"])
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
    set_machine_config(PERMISSIONS="private")
    response = client.post(base + "s", {"url": other.url}, content_type="application/json")
    assert response.status_code == 200, response.content
    created = Snapshot.objects.get(pk=response.json()["id"])
    assert created.pk != other.pk and created.created_by == member
    assert created.permissions == created.crawl.permissions == "private"
    assert client.patch(url, {"action": "pause"}, content_type="application/json").status_code == 200
    assert client.delete(f"{base}/{other.pk}").status_code == 404
    member.is_staff = False
    member.save(update_fields=["is_staff"])
    assert client.delete(url).status_code == 401
    own.refresh_from_db()
    assert own.status != Snapshot.DELETING_STATE
    member.is_staff = True
    member.save(update_fields=["is_staff"])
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
    set_machine_config(PUBLIC_INDEX=False)
    assert client.get("/api/v1/core/snapshots/export/jsonl").status_code == 401


def test_sharing_changes_read_scope_without_transferring_ownership(member, library, admin_user, admin_client):
    own = capture(admin_user, "https://www.computerhistory.org/")
    endpoint = f"/admin/core/snapshot/{own.pk}/set-permissions/"
    auth = "/admin/core/snapshot/auth/"

    set_machine_config(EMAIL_HOST="")
    assert b"data-send-email" not in admin_client.get("/admin/core/snapshot/", HTTP_HOST=ADMIN_TEST_HOST).content
    assert admin_client.post(endpoint, {"email": "guest@history.example.org"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403

    def share(access, expected=200):
        response = admin_client.post(endpoint, {"recipient": member.pk, "access": access}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == expected, response.content

    share("write", 400)
    assert library.get(auth, {"snapshot": own.pk}).status_code == 404
    share("read")
    assert library.get("/public/").context["object_list"] == [own]
    assert library.get(auth, {"snapshot": own.pk}).status_code == 302
    share("remove")
    assert library.get(auth, {"snapshot": own.pk}).status_code == 404
    assert not library.get("/public/").context["object_list"]
    share("read")
    assert library.get(auth, {"snapshot": own.pk}).status_code == 302
    own.refresh_from_db()
    assert own.created_by == admin_user and own.permissions == "private"


@pytest.mark.parametrize("nested", [False, True])
def test_private_smart_folder_link_uses_the_viewers_snapshot_access(member, library, admin_user, admin_client, nested):
    from archivebox.core.models import Folder

    set_machine_config(EMAIL_HOST="")
    parent = Folder.objects.create(name="Unshared research", created_by=admin_user, permissions="private") if nested else None
    folder = Folder.objects.create(
        name="Django documentation",
        parent=parent,
        created_by=admin_user,
        permissions="private",
        rules={"field": "url", "lookup": "icontains", "value": "docs.djangoproject.com"},
    )
    public = capture(admin_user, "https://docs.djangoproject.com/en/stable/topics/auth/", "public")
    private = capture(admin_user, "https://docs.djangoproject.com/en/stable/topics/db/")
    capture(admin_user, "https://www.python.org/", "public")
    endpoint = f"/admin/core/folder/{folder.pk}/set-permissions/"
    copied = admin_client.get(endpoint, HTTP_HOST=ADMIN_TEST_HOST).json()["url"]
    assert library.get(copied, follow=True).status_code == 404
    assert admin_client.post(endpoint, {"recipient": member.pk, "access": "read"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    response = library.get(copied, follow=True)
    assert response.status_code == 200
    assert response.context["object_list"] == [public]
    if parent:
        assert parent.name.encode() not in response.content and str(parent.pk).encode() not in response.content
        assert library.get("/public/", {"folder": parent.pk}).status_code == 404
        member.is_staff = True
        member.save(update_fields=["is_staff"])
        grant(member, "core.view_folder", "core.view_snapshot")
        staff_view = library.get(copied, follow=True)
        assert staff_view.status_code == 200 and folder.name.encode() in staff_view.content
        assert parent.name.encode() not in staff_view.content and str(parent.pk).encode() not in staff_view.content
        member.is_staff = False
        member.save(update_fields=["is_staff"])
        folder.refresh_from_db()
        assert folder.parent_id == parent.pk
    assert not private.shared_with.exists()
    private.shared_with.add(member)
    assert set(library.get(copied, follow=True).context["object_list"]) == {public, private}
    assert admin_client.post(endpoint, {"recipient": member.pk, "access": "remove"}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert library.get(copied, follow=True).status_code == 404


def test_folder_sharing_inherits_and_revokes(member, library, admin_user, admin_client):
    from archivebox.core.models import Folder

    root = Folder.objects.create(name="Research", created_by=admin_user, permissions="private")
    folder = Folder.objects.create(name="Papers", parent=root, created_by=admin_user, permissions="private")
    paper = capture(admin_user, "https://docs.djangoproject.com/en/stable/topics/auth/")
    Snapshot.objects.filter(pk=paper.pk).update(folder=folder)
    outside = capture(admin_user, "https://www.python.org/community/")
    endpoint = f"/admin/core/folder/{root.pk}/set-permissions/"

    def share(access):
        response = admin_client.post(endpoint, {"recipient": member.pk, "access": access}, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200, response.content

    assert library.get("/public/", {"folder": folder.pk}).status_code == 404
    share("read")
    assert library.get("/public/", {"folder": folder.pk}).context["object_list"] == [paper]
    assert library.get("/public/").context["object_list"] == [paper]
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot", "core.change_snapshot", "core.view_folder")
    url = f"/admin/core/snapshot/{paper.pk}/change/"
    assert not library.get(url).context["has_change_permission"]
    share("write")
    folder.shared_with.add(member)
    child = f"/admin/core/folder/{folder.pk}/set-permissions/"
    from lxml.html import fromstring

    controls = fromstring(admin_client.get(child, HTTP_HOST=ADMIN_TEST_HOST).json()["html"])
    row = controls.xpath('//select[@aria-label="Access for audrey"]/..')[0]
    assert row.xpath(".//option[@selected]/@value") == ["write"]
    assert row.xpath(".//button/@title") == [f"Inherited from {root.name}"]
    assert row.xpath(".//button/@data-permissions-url") == [endpoint]
    page = library.get(url)
    assert b"data-change-share=" not in page.content
    form = page.context["adminform"].form
    assert "title" in form.fields
    assert {"permissions_config", "config", "crawl", "folder"}.isdisjoint(form.fields)
    response = library.post(
        url,
        {
            "url": paper.url,
            "title": "Django authentication",
            "permissions_config": "public",
            "status": paper.status,
            "bookmarked_at_0": paper.bookmarked_at.date().isoformat(),
            "bookmarked_at_1": paper.bookmarked_at.time().isoformat(),
            "_save": "Save",
        },
    )
    assert response.status_code == 302, response.context and response.context["adminform"].form.errors
    paper.refresh_from_db()
    assert paper.title == "Django authentication" and paper.permissions == "private" and paper.folder_id == folder.pk
    assert library.post(f"/admin/core/snapshot/{paper.pk}/set-permissions/", {"permissions": "public"}).status_code == 403
    assert library.get(f"/admin/core/snapshot/{outside.pk}/change/").status_code == 302
    share("remove")
    assert not library.get(url).context["has_change_permission"]
    folder.shared_with.remove(member)
    assert library.get(url).status_code == 302
    assert not root.shared_with.exists() and not root.editors.exists()


def test_single_user_permissions_and_transfer(admin_client, admin_user, member, library):
    user_form = admin_client.get(f"/admin/auth/user/{member.pk}/change/", HTTP_HOST=ADMIN_TEST_HOST)
    assert user_form.status_code == 200
    assert b'name="groups"' not in user_form.content and b'name="user_permissions"' in user_form.content
    assert admin_client.get("/admin/auth/group/", HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    paper = capture(admin_user, "https://www.loc.gov/collections/")
    path = paper.archive_path_from_db
    endpoint = f"/admin/core/snapshot/{paper.pk}/set-permissions/"
    assert admin_client.post(endpoint, {"owner": member.pk}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 400
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot", "core.change_snapshot")
    assert admin_client.post(endpoint, {"owner": member.pk}, HTTP_HOST=ADMIN_TEST_HOST).status_code == 200
    assert library.post(endpoint, {"permissions": "unlisted"}).status_code == 200
    paper.refresh_from_db()
    assert paper.owner == member and paper.crawl.created_by == admin_user
    assert paper.archive_path_from_db == path and paper.permissions == "unlisted"
    assert library.post(endpoint, {"owner": admin_user.pk}).status_code == 200
    assert library.post(endpoint, {"permissions": "public"}).status_code == 403


def test_tag_assignment_follows_snapshot_access(member, library, client, admin_user):
    from archivebox.core.models import Tag
    from archivebox.tests.conftest import WEB_TEST_HOST, API_TEST_HOST

    set_machine_config(PUBLIC_INDEX=True)
    grant(member, "core.view_snapshot")
    own = capture(member, "https://docs.python.org/3/library/")
    other = capture(admin_user, "https://docs.djangoproject.com/")
    own.shared_with.add(member)
    own.save_tags(["bookclub"], created_by=member)
    other.save_tags(["bookclub"], created_by=admin_user)
    tag = Tag.objects.get(name="bookclub")
    assert tag.snapshot_set.count() == 2
    autocomplete = "/api/v1/core/tags/autocomplete/?q=book"
    assert library.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"] == []
    member.is_staff = True
    member.save(update_fields=["is_staff"])
    assert library.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"][0]["num_snapshots"] == 1
    member.is_staff = False
    member.save(update_fields=["is_staff"])
    for visibility, published in (("private", False), ("public", True), ("unlisted", False)):
        Snapshot.objects.filter(pk=own.pk).update(config={"PERMISSIONS": visibility})
        assert (b"bookclub" in client.get("/public/?sidebar=tags", HTTP_HOST=WEB_TEST_HOST).content) == published
        assert bool(client.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"]) == published
        assert bool(library.get(autocomplete, HTTP_HOST=API_TEST_HOST).json()["tags"]) == published
        for query in ("tag:bookclub", "tags__name__in:bookclub,history", "tags__name__not_in:history,travel"):
            assert library.get("/public/", {"q": query}).context["object_list"] == [own], query
            rows = client.get("/public/", {"q": query}, HTTP_HOST=WEB_TEST_HOST).context["object_list"]
            assert rows == ([own] if published else []), query
        export = client.get("/api/v1/core/snapshots/export/jsonl", HTTP_HOST=API_TEST_HOST)
        assert (b"bookclub" in b"".join(export.streaming_content)) == published
    redirect = client.get(f"/snapshot/{own.pk}/", HTTP_HOST=ADMIN_TEST_HOST)
    assert redirect.status_code == 302
    snapshot_response = client.get(redirect.url, HTTP_HOST=WEB_TEST_HOST)
    assert snapshot_response.status_code == 200 and b"bookclub" in snapshot_response.content


def test_member_folder_visibility_and_metadata(member, admin_user, library, client):
    from archivebox.core.models import Folder
    from archivebox.tests.conftest import WEB_TEST_HOST

    set_machine_config(PUBLIC_INDEX=True)
    folder = Folder.objects.create(name="Research notes", created_by=member, permissions="private")
    other = Folder.objects.create(name="Drafts", created_by=admin_user, permissions="private")
    own = capture(member, "https://docs.djangoproject.com/en/6.0/topics/db/", "public")
    Snapshot.objects.filter(pk=own.pk).update(folder=folder)
    folder.shared_with.add(member)
    own.save_tags(["research"], created_by=member)
    assert library.get("/public/", {"folder": folder.pk}).context["object_list"] == [own]
    assert client.get("/public/", {"folder": folder.pk}, HTTP_HOST=WEB_TEST_HOST).status_code == 404
    from archivebox.tests.conftest import API_TEST_HOST

    export = library.get("/api/v1/core/snapshots/export/jsonl?public_only=1", HTTP_HOST=API_TEST_HOST)
    metadata = b"".join(export.streaming_content)
    assert b"research" in metadata and b"Research notes" not in metadata
    folder.parent = other
    folder.save()
    # Moving a shared folder changes its path, not the explicit grant. Its
    # private parent must never appear in the guest's page or breadcrumbs.
    moved = library.get("/public/", {"folder": folder.pk})
    assert moved.status_code == 200 and moved.context["object_list"] == [own]
    assert other.name.encode() not in moved.content and str(other.pk).encode() not in moved.content
    assert library.get("/public/", {"folder": other.pk}).status_code == 404
    folder.shared_with.remove(member)
    assert library.get("/public/", {"folder": folder.pk}).status_code == 404


def test_shared_folder_picker_starts_at_visible_root(member, admin_user, library):
    from django.urls import reverse
    from archivebox.core.models import Folder

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_folder")
    parent = Folder.objects.create(name="Draft proposals", created_by=admin_user, permissions="private")
    child = Folder.objects.create(name="Reading", parent=parent, created_by=admin_user, permissions="private")
    child.shared_with.add(member)
    picker = "/api/v1/core/folders/autocomplete/"
    expected = [{"id": str(child.pk), "name": "Reading"}]
    rules = reverse("admin:core_folder_rules")
    lookup = {"app_label": "core", "model_name": "snapshot", "field_name": "folder", "term": "Reading"}
    assert library.get(reverse("admin:autocomplete"), lookup).json()["results"] == [{"id": str(child.pk), "text": "Reading"}]
    assert library.get(picker, {"q": "Reading"}).json()["choices"] == expected
    assert library.get(picker, {"q": "Draft proposals / Reading"}).json()["choices"] == []
    assert library.get(rules, {"related_field": "crawl__folder", "q": "Reading"}).json()["choices"] == expected
    assert library.get(rules, {"folder_id": str(child.pk)}).json()["parent_choice"] is None
    params = {"operator": "folder", "prefix": "Reading"}
    assert library.get("/public/search-suggestions/", params).json()["values"] == ["Reading"]
    listing = reverse("admin:core_folder_changelist")
    for endpoint in (listing, reverse("admin:core_folder_change", args=[child.pk]), listing + "export.csv", listing + "export.jsonl"):
        result = library.get(endpoint, {"q": "Reading"} if endpoint == listing else {})
        assert result.status_code == 200, endpoint
        body = b"".join(result.streaming_content) if result.streaming else result.content
        assert b"Reading" in body and parent.name.encode() not in body and str(parent.pk).encode() not in body, endpoint
    parent.shared_with.add(member)
    assert parent.name.encode() in library.get(listing, {"q": "Reading"}).content
    assert library.get(picker, {"q": "Reading"}).json()["choices"] == [{"id": str(child.pk), "name": "Draft proposals / Reading"}]
    parent.shared_with.remove(member)
    child.shared_with.remove(member)
    assert library.get(picker, {"q": "Reading"}).json()["choices"] == []
    assert library.get(reverse("admin:autocomplete"), lookup).json()["results"] == []


@pytest.mark.parametrize("model,field", [("core/tag", "tags"), ("personas/persona", "crawl__persona"), ("crawls/crawl", "crawl")])
def test_staff_lists_and_rule_choices_use_the_same_grants(member, admin_user, library, model, field):
    from django.urls import reverse
    from archivebox.core.models import Tag
    from archivebox.personas.models import Persona

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_folder", "core.view_snapshot", "core.view_tag", "personas.view_persona", "crawls.view_crawl")
    rows = []
    for owner, label, visibility, url in (
        (admin_user, "Reading history", "private", "https://www.loc.gov/"),
        (admin_user, "Reading group", "unlisted", "https://www.gutenberg.org/"),
        (member, "Reading list", "private", "https://openlibrary.org/"),
    ):
        snap = capture(owner, url, visibility)
        snap.save_tags([label], created_by=owner)
        persona = Persona.objects.create(created_by=owner, name=label, config={"PERMISSIONS": visibility})
        crawl = snap.crawl
        crawl.label = label
        crawl.config = {"PERMISSIONS": visibility}
        crawl.save(update_fields=["label", "config"])
        rows.append({"core/tag": Tag.objects.get(name=label), "personas/persona": persona, "crawls/crawl": crawl}[model])
    expected = {str(rows[-1].pk)}
    app, source, relation = {
        "core/tag": ("core", "snapshottag", "tag"),
        "personas/persona": ("crawls", "crawl", "persona"),
        "crawls/crawl": ("crawls", "crawlschedule", "template"),
    }[model]
    lookup = {"app_label": app, "model_name": source, "field_name": relation, "term": "Reading"}
    suggestions = library.get(reverse("admin:autocomplete"), lookup).json()
    assert {row["id"] for row in suggestions["results"]} == expected and not suggestions["pagination"]["more"]
    listing = library.get(f"/admin/{model}/", {"q": "Reading"})
    assert listing.status_code == 200
    assert {str(row.pk) for row in listing.context["cl"].result_list} == expected
    related = library.get(reverse("admin:core_folder_rules"), {"related_field": field, "q": "Reading"})
    assert related.status_code == 200
    assert {str(row["id"]) for row in related.json()["choices"]} == expected
    mode = model.split("/")[1] + "s"
    sidebar = library.get(reverse("admin-sidebar"), {"sidebar": mode, "sidebar_q": "Reading", "sidebar_sort": "name"})
    assert sidebar.status_code == 200
    assert b"Reading list" in sidebar.content and b"Reading history" not in sidebar.content and b"Reading group" not in sidebar.content


def test_folder_picker_pages_across_shared_roots(member, admin_user, library):
    from archivebox.core.models import Folder

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_folder")
    for idx in range(22):
        parent = Folder.objects.create(name=f"Collection {idx}", created_by=admin_user, permissions="private")
        child = Folder.objects.create(name=f"Letters {idx:02d}", parent=parent, created_by=admin_user, permissions="private")
        child.shared_with.add(member)
    picker = "/api/v1/core/folders/autocomplete/"
    first = library.get(picker, {"q": "Letters"}).json()
    assert len(first["choices"]) == 20 and first["next"]
    second = library.get(picker, {"q": "Letters", "after": first["next"]}).json()
    assert not second["next"]
    assert [row["name"] for row in first["choices"] + second["choices"]] == [f"Letters {idx:02d}" for idx in range(22)]


def test_folder_grants_stay_in_the_snapshot_query(member, admin_user):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from archivebox.core.models import Folder
    from archivebox.core.permissions import can_read_private_snapshot, scoped_records

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    root = Folder.objects.create(name="Library", created_by=admin_user, permissions="private")
    child = Folder.objects.create(name="Periodicals", parent=root, created_by=admin_user, permissions="private")
    root.shared_with.add(member)
    article = capture(admin_user, "https://www.loc.gov/collections/chronicling-america/")
    Snapshot.objects.filter(pk=article.pk).update(folder=child)
    with CaptureQueriesContext(connection) as queries:
        visible = scoped_records(member, Snapshot.objects.all())
        assert list(visible.values_list("pk", flat=True)) == [article.pk]
    # A single page must not read the whole folder tree into Python or bind
    # a parameter per descendant. Reusing the query must also see revocation.
    assert len(queries) == 1
    assert not scoped_records(member, Snapshot.objects.all(), "change").exists()
    article.refresh_from_db()
    assert can_read_private_snapshot(member, article)
    Snapshot.objects.filter(pk=article.pk).update(folder=None)
    assert not can_read_private_snapshot(member, article)
    Snapshot.objects.filter(pk=article.pk).update(folder=child)
    root.shared_with.remove(member)
    assert not visible.exists()
    assert not can_read_private_snapshot(member, article)


def test_shared_snapshot_graph_uses_only_its_snapshot_grant(member, library, admin_user):
    from urllib.parse import urlsplit

    from archivebox.core.routes_util import build_snapshot_url

    snapshot = capture(admin_user, "https://www.python.org/")
    child = capture(admin_user, "https://pypi.org/")
    child.parent_snapshot = snapshot
    child.save(update_fields=["parent_snapshot"])
    snapshot.shared_with.add(member)
    grant(member, "core.view_snapshot")
    directory = snapshot.output_dir / "parse_dom_outlinks"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "urls.jsonl").write_text('{"type":"Snapshot","url":"https://docs.python.org/3/"}\n')

    from archivebox.core.models import ArchiveResult

    size = (directory / "urls.jsonl").stat().st_size
    result = ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="parse_dom_outlinks",
        status="succeeded",
        output_str="urls.jsonl",
        output_files={"urls.jsonl": {"size": size, "mimetype": "application/x-ndjson"}},
        output_size=size,
    )
    # As in a browser, the snapshot origin never receives the admin login.
    route = urlsplit(build_snapshot_url(str(snapshot.pk), f"_card/{result.pk}"))
    card = route.path + "?card=networkgraph"
    preview = "/parse_dom_outlinks/urls.jsonl?card=networkgraph&preview=1"
    snapshot_client = Client(HTTP_HOST=route.netloc)
    for path in (route.path, card, preview):
        assert snapshot_client.get(path).status_code == 302
    auth = library.get("/admin/core/snapshot/auth/", {"snapshot": snapshot.pk, "next": route.path})
    assert auth.status_code == 302
    target = urlsplit(auth["Location"])
    assert snapshot_client.get(f"{target.path}?{target.query}", HTTP_HOST=target.netloc).status_code == 302
    for path in (route.path, card, preview):
        response = snapshot_client.get(path)
        assert response.status_code == 200
        assert b"pypi.org" not in response.content
    assert b"networkGraph(" in response.content
    assert b"docs.python.org" in b"".join(streaming_content(snapshot_client.get("/parse_dom_outlinks/urls.jsonl")))
    snapshot.shared_with.remove(member)
    for path in (route.path, card, preview):
        assert snapshot_client.get(path).status_code == 302


def test_shared_paper_uses_snapshot_scope_for_collection_and_pdf_metadata(member, library, admin_user):
    import json

    from django.urls import reverse

    from archivebox.core.models import ArchiveResult

    member.is_staff = True
    member.save(update_fields=["is_staff"])
    grant(member, "core.view_snapshot")
    snapshot = capture(admin_user, "https://doi.org/10.1109/FOCS.2017.78")
    output = snapshot.output_dir / "citationgraph/ScholarlyArticle.jsonld"
    output.parent.mkdir(parents=True, exist_ok=True)
    title = "Approximating the Held-Karp Bound for Metric TSP in Nearly-Linear Time"
    doi = "https://doi.org/10.1109/focs.2017.78"
    reference = "https://doi.org/10.1287/moor.20.2.257"
    article = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "ScholarlyArticle", "@id": doi, "headline": title, "identifier": doi, "url": doi, "citation": [{"@id": reference}]},
            {
                "@type": "ScholarlyArticle",
                "@id": reference,
                "headline": "Fast Approximation Algorithms for Fractional Packing and Covering Problems",
            },
        ],
    }
    output.write_text(json.dumps(article))
    ArchiveResult.objects.create(
        snapshot=snapshot,
        plugin="citationgraph",
        status="succeeded",
        output_str=output.name,
        output_files={output.name: {"size": output.stat().st_size, "mimetype": "application/ld+json"}},
    )
    path = reverse("citationgraph-paper", args=[snapshot.pk])
    raw = reverse("admin:core_snapshot_preview", args=[snapshot.pk, "citationgraph", "works.json"], query={"metadata": 1})
    metadata = reverse("admin:core_snapshot_preview", args=[snapshot.pk, "citationgraph", output.name], query={"metadata": 1})
    # Both the viewer and on-demand data must lose access immediately on revocation.
    for shared in (False, True, False):
        if shared:
            snapshot.shared_with.add(member)
        else:
            snapshot.shared_with.remove(member)
        assert library.get(raw).status_code == 404
        for url in (path, path + "?neighbors=1", metadata):
            response = library.get(url)
            assert response.status_code == (200 if shared else 404), url
            if shared and url == path:
                assert title.encode() in response.content
            if shared and url == metadata:
                assert response.json() == article
        batch = library.get(path, {"titles": "references", "indices": "0"})
        assert batch.status_code == (200 if shared else 404)
        if shared:
            assert batch.json() == {}
            assert library.get(path, {"titles": "references", "indices": "1"}).status_code == 404
            set_machine_config(CITATIONGRAPH_ENABLED=False)
            assert library.get(path).status_code == 200
            assert library.get(path, {"titles": "references", "indices": "0"}).status_code == 403
