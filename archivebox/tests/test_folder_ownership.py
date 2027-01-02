from archivebox.tests import user_manager
import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from archivebox.core.models import Folder
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_persona_cookies

pytestmark = pytest.mark.django_db
HOST = {"HTTP_HOST": ADMIN_TEST_HOST}


def test_inline_folder_records_creator_and_preserves_it_on_edit(admin_client, admin_user):
    other = user_manager().create_user(username="other-folder-owner")
    response = admin_client.post("/admin/core/folder/save/", {"name": "Reading", "created_by": other.pk}, **HOST)
    assert response.status_code == 200, response.content
    folder = Folder.objects.get(pk=response.json()["id"])
    assert folder.created_by_id == admin_user.pk
    folder.created_by = other
    folder.save()
    response = admin_client.post(
        "/admin/core/folder/save/",
        {"folder_id": folder.pk, "name": "Read later", "created_by": admin_user.pk},
        **HOST,
    )
    assert response.status_code == 200, response.content
    folder.refresh_from_db()
    assert folder.created_by_id == other.pk
    other.delete()
    folder.refresh_from_db()
    assert folder.created_by_id is None
    assert folder.name == "Read later"


def test_share_defaults_to_creator_or_system_and_preserves_transfers(admin_client, admin_user):
    system, _ = get_user_model().objects.get_or_create(username="system", defaults={"is_staff": True, "is_superuser": True})
    folder = Folder.objects.create(name="Reading list", rules={"query": "domain:loc.gov"})
    endpoint = f"/admin/core/folder/{folder.pk}/set-permissions/"
    assert admin_client.get(endpoint, **HOST).json()["owner"] == str(system.pk)
    assert admin_client.post(endpoint, {"recipient": system.pk, "access": "read"}, **HOST).status_code == 400
    creator = user_manager().create_user(username="librarian", is_staff=True)
    folder.created_by = creator
    folder.save()
    assert admin_client.get(endpoint, **HOST).json()["owner"] == str(creator.pk)
    assert admin_client.post(endpoint, {"owner": admin_user.pk}, **HOST).status_code == 200
    assert admin_client.get(endpoint, **HOST).json()["owner"] == str(admin_user.pk)
    assert admin_client.post(endpoint, {"owner": creator.pk}, **HOST).status_code == 200
    folder.refresh_from_db()
    assert folder.owner_id is None and folder.created_by_id == creator.pk
    creator.is_active = False
    creator.save(update_fields=["is_active"])
    data = admin_client.get(endpoint, **HOST).json()
    assert data["owner"] == str(creator.pk)
    from lxml.html import fromstring

    assert fromstring(data["html"]).xpath('//select[@aria-label="Owner"]/option[@selected]/@value') == [str(creator.pk)]


def test_admin_folder_add_records_creator(admin_client, admin_user):
    url = "/admin/core/folder/add/"
    assert admin_client.get(url, **HOST).context["adminform"].form["permissions"].value() == "public"
    response = admin_client.post(url, {"name": "Admin folder", "permissions": "private", "position": 0, "_save": "Save"}, **HOST)
    assert response.status_code == 302, response.content
    folder = Folder.objects.get(name="Admin folder")
    assert folder.created_by_id == admin_user.pk
    assert folder.permissions == "private"


def test_folder_paths_are_unique_not_names(admin_client):
    a = Folder.objects.create(name="A")
    b = Folder.objects.create(name="B")
    for parent in [a, b]:
        response = admin_client.post("/admin/core/folder/save/", {"name": "C", "parent": parent.pk}, **HOST)
        assert response.status_code == 200, response.content
    response = admin_client.post("/admin/core/folder/save/", {"name": "C", "parent": a.pk}, **HOST)
    assert response.status_code == 400
    response = admin_client.post("/admin/core/folder/save/", {"name": " A "}, **HOST)
    assert response.status_code == 400
    c = Folder.objects.get(parent=b, name="C")
    response = admin_client.post("/admin/core/folder/move/", {"folder_id": c.pk, "target_id": a.pk, "placement": "inside"}, **HOST)
    assert response.status_code == 400
    c.refresh_from_db()
    assert c.parent_id == b.pk
    assert Folder.objects.filter(name="C").count() == 2


def test_database_enforces_root_and_sibling_uniqueness():
    defaults = set(Folder.objects.values_list("name", flat=True))
    root = Folder.objects.create(name="A")
    Folder.objects.create(name="C", parent=root)
    for name, parent in [("A", None), ("C", root)]:
        with pytest.raises(IntegrityError), transaction.atomic():
            Folder.objects.bulk_create([Folder(name=name, parent=parent)])
    assert set(Folder.objects.values_list("name", flat=True)) == {"A", "C", *defaults}


def test_inline_folders_append_and_preserve_manual_order(admin_client):
    first = Folder.objects.get(name="📥 Inbox")
    assert first.position == 0
    names = ["📥 Inbox", "⭐️ Favorites", "🗂️ Media Types", "Sizes", "Years", "Zebra", "Apple"]
    ids = []
    for name in ["Zebra", "Apple"]:
        response = admin_client.post("/admin/core/folder/save/", {"name": name}, **HOST)
        assert response.status_code == 200, response.content
        ids.append(response.json()["id"])
    assert list(Folder.objects.filter(parent=None).values_list("name", "position")) == [(name, i) for i, name in enumerate(names)]
    response = admin_client.post("/admin/core/folder/move/", {"folder_id": ids[1], "target_id": first.pk, "placement": "before"}, **HOST)
    assert response.status_code == 200, response.content
    response = admin_client.post("/admin/core/folder/save/", {"folder_id": ids[1], "name": "Renamed"}, **HOST)
    assert response.status_code == 200, response.content
    assert list(Folder.objects.filter(parent=None).values_list("name", "position")) == [
        (name, i) for i, name in enumerate(["Renamed", *names[:-1]])
    ]
    for name in ["Z child", "A child"]:
        response = admin_client.post("/admin/core/folder/save/", {"name": name, "parent": ids[0]}, **HOST)
        assert response.status_code == 200, response.content
    assert list(Folder.objects.filter(parent_id=ids[0]).values_list("name", "position")) == [("Z child", 0), ("A child", 1)]


def test_share_review_keeps_previous_owners_inherited_access(admin_client, admin_user, snapshot):
    from lxml.html import fromstring
    from archivebox.personas.models import Persona

    parent = Folder.objects.create(name="Library", created_by=admin_user, permissions="private")
    snapshot.folder = parent
    snapshot.config = {"PERMISSIONS": "private"}
    snapshot.save(update_fields=["folder", "config"])
    persona = Persona.objects.create(name="Research", created_by=admin_user)
    snapshot.crawl.persona = persona
    snapshot.crawl.save(update_fields=["persona"])
    set_persona_cookies(snapshot.crawl, "example.com")
    owner = user_manager().create_user(username="maya", is_staff=True)
    url = f"/admin/core/snapshot/{snapshot.pk}/set-permissions/"
    draft = {"share_action": "save", "owner": owner.pk}
    response = admin_client.post(url, draft, **HOST)
    audience = fromstring(response.json()["review"]).xpath('//*[@class="share-audience"]')[0].text_content()
    assert admin_user.username in audience and "Editor" in audience
    assert "maya" in audience and "New owner" in audience
    snapshot.refresh_from_db()
    assert snapshot.owner_id is None
    assert "review" in admin_client.post(url, {**draft, "share_action": "confirmed"}, **HOST).json()
    snapshot.refresh_from_db()
    assert snapshot.owner_id is None
    response = admin_client.post(url, {**draft, "share_action": "confirmed", "confirmation": response.json()["confirmation"]}, **HOST)
    assert response.json()["owner"] == str(owner.pk)
    snapshot.refresh_from_db()
    assert snapshot.owner == owner


def test_bulk_share_review_follows_crawl_overrides(admin_client, admin_user):
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona

    persona = Persona.objects.create(name="Library", created_by=admin_user)
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, persona=persona, config={"PERMISSIONS": "private"})
    set_persona_cookies(crawl, "www.loc.gov", "www.nasa.gov")
    original = Snapshot.objects.create(crawl=crawl, url=crawl.urls)
    override = Snapshot.objects.create(crawl=crawl, url="https://www.nasa.gov/", config={"PERMISSIONS": "unlisted"})
    url = "/admin/crawls/crawl/"
    draft = {"action": "set_crawl_permissions", "index": "0", "_selected_action": str(crawl.pk), "permissions": "public"}
    response = admin_client.post(url, {**draft, "share_action": "save"}, **HOST)
    review = response.json()["review"]
    assert "1 snapshot" in review and "loc.gov" in review and "nasa.gov" not in review
    for attempt in (draft, {**draft, "share_action": "confirmed"}):
        assert "review" in admin_client.post(url, attempt, **HOST).json()
    original.refresh_from_db()
    assert original.permissions == "private"
    response = admin_client.post(url, {**draft, "share_action": "confirmed", "confirmation": response.json()["confirmation"]}, **HOST)
    assert response.json()["redirect"] == url
    original.refresh_from_db()
    override.refresh_from_db()
    assert original.permissions == "public" and override.permissions == "unlisted"


def test_folder_share_batch_is_atomic_and_groups_writes(admin_client, admin_user):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    folder = Folder.objects.create(name="Research", created_by=admin_user, permissions="private")
    staff = get_user_model().objects.bulk_create([get_user_model()(username=f"staff{i}", is_staff=True) for i in range(12)])
    guest = user_manager().create_user(username="reader")
    folder.shared_with.add(*staff)
    endpoint = f"/admin/core/folder/{folder.pk}/set-permissions/"
    changes = {f"access_{u.pk}": "write" for u in staff}
    draft = {"share_action": "save", "permissions": "public", **changes}
    response = admin_client.post(endpoint, {**draft, f"access_{guest.pk}": "write"}, **HOST)
    assert response.status_code == 400
    folder.refresh_from_db()
    assert folder.permissions == "private" and not folder.editors.exists()
    assert folder.shared_with.count() == len(staff)
    with CaptureQueriesContext(connection) as queries:
        response = admin_client.post(endpoint, {**draft, f"access_{guest.pk}": "read"}, **HOST)
    assert response.status_code == 200
    assert set(folder.editors.all()) == set(staff)
    assert list(folder.shared_with.all()) == [guest]
    for relation in (folder.shared_with, folder.editors):
        table = relation.through._meta.db_table
        writes = [q for q in queries if q["sql"].startswith(("INSERT", "DELETE")) and table in q["sql"]]
        assert len(writes) <= 2


def test_share_review_matches_only_cookie_hosts_before_grouping(admin_client, admin_user):
    import json
    from lxml.html import fromstring
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona

    persona = Persona.objects.create(name="Library", created_by=admin_user)
    persona.ensure_dirs()
    folder = Folder.objects.create(name="Research", created_by=admin_user, permissions="private")
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, persona=persona, folder=folder)
    for host in ("www.loc.gov", "catalog.loc.gov", "news.google.co.uk", "www.nasa.gov", "notgoogle.co.uk"):
        Snapshot.objects.create(crawl=crawl, url=f"https://{host}/", folder=folder, config={"PERMISSIONS": "private"})
    endpoint = f"/admin/core/folder/{folder.pk}/set-permissions/"
    draft = {"share_action": "save", "permissions": "public"}
    (persona.path / "cookies.txt").write_text("#HttpOnly_.google.co.uk\tTRUE\t/\tTRUE\t0\treader\tprivate-value\n")
    (persona.path / "auth.json").write_text(
        json.dumps(
            {
                "cookies": [{"name": "session", "value": "private-value", "domain": "catalog.loc.gov", "hostOnly": True}],
                "origins": [{"origin": "https://www.nasa.gov", "localStorage": [{"name": "key", "value": "private-value"}]}],
            },
        ),
    )
    response = admin_client.post(endpoint, draft, **HOST)
    review = response.json()["review"]
    assert "private-value" not in review
    assert len(fromstring(review).xpath('//*[@class="share-persona"]')) == 1
    danger = fromstring(review).xpath('//*[contains(@class, "share-persona")][.//strong[@class="danger"]]')
    assert len(danger) == 1
    content = danger[0].text_content()
    assert "2 logged-in snapshots" in content and "google.co.uk" in content and "loc.gov" in content
    assert "nasa.gov" not in content and "notgoogle.co.uk" not in content
    links = fromstring(review).xpath('//a[@class="share-snapshots"]')
    assert len(links) == 2 and all(link.get("target") == "_blank" for link in links)
    full, affected = (admin_client.get(link.get("href"), **HOST) for link in links)
    assert full.context["cl"].result_count == 5
    assert {row.url for row in affected.context["cl"].result_list} == {"https://catalog.loc.gov/", "https://news.google.co.uk/"}
    folder.refresh_from_db()
    assert folder.permissions == "private"
    (persona.path / "cookies.txt").write_text("")
    (persona.path / "auth.json").write_text('{"cookies": []}')
    response = admin_client.post(endpoint, draft, **HOST)
    assert "review" not in response.json()
    folder.refresh_from_db()
    assert folder.permissions == "public"


def test_single_share_review_uses_current_persona_domains(admin_client, admin_user, snapshot):
    import json

    set_persona_cookies(snapshot.crawl, "example.com")
    path = snapshot.output_dir / "headers" / "headers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"request_headers": {"cookie": "reader=private-value"}}))
    url = f"/admin/core/snapshot/{snapshot.pk}/set-permissions/"
    draft = {"share_action": "save", "permissions": "unlisted"}
    review = admin_client.post(url, draft, **HOST).json()["review"]
    assert "Dangerous to share" in review and "private-value" not in review
    snapshot.refresh_from_db()
    assert snapshot.permissions != "unlisted"

    # An unrelated cookie and a historical request must give the same
    # decision as a bulk share after the matching cookie is removed.
    set_persona_cookies(snapshot.crawl, "other.example.com")
    assert "review" not in admin_client.post(url, draft, **HOST).json()
    snapshot.refresh_from_db()
    assert snapshot.permissions == "unlisted"


def test_capture_share_requires_fresh_approval_for_each_login_and_persona(admin_user, admin_client):
    from archivebox.core.models import Snapshot
    from archivebox.core.share_review import approved_captures, capture_share
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona

    persona = Persona.objects.create(name="Library", created_by=admin_user)
    persona.ensure_dirs()
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, persona=persona)
    public = Snapshot.objects.create(crawl=crawl, url="https://www.loc.gov/", config={"PERMISSIONS": "public"})
    matches = Snapshot.objects.filter(crawl=crawl)
    request = admin_client.get("/admin/", **HOST).wsgi_request
    scope, html = capture_share(request, matches, "Kiwix")
    assert not html
    assert list(approved_captures(matches, scope)) == [public]
    (persona.path / "cookies.txt").write_text("#HttpOnly_.loc.gov\tTRUE\t/\tTRUE\t0\treader\tprivate-value\n")
    assert not approved_captures(matches, scope).exists()
    scope, html = capture_share(request, matches, "Kiwix")
    assert "data-anonymize" in html
    assert "Dangerous to share" in html and "www.loc.gov" in html and "private-value" not in html
    Snapshot.objects.create(crawl=crawl, url="https://catalog.loc.gov/", config={"PERMISSIONS": "public"})
    assert list(approved_captures(matches, scope)) == [public]
    other, _ = Persona.objects.get_or_create(name="Anonymous", defaults={"created_by": admin_user})
    anon = Crawl.objects.create(urls="https://www.nasa.gov/", created_by=admin_user, persona=other)
    Snapshot.objects.create(crawl=anon, url=anon.urls, config={"PERMISSIONS": "public"})
    _, mixed = capture_share(request, Snapshot.objects.filter(crawl__in=[anon, crawl]), "ArchiveBox")
    assert "2 logged-in snapshots" in mixed
    assert "Anonymous" in mixed and "Safe to share" in mixed and "Dangerous to share" in mixed and "data-anonymize" in mixed
    from archivebox.core.share_review import record_persona_cookies

    record_persona_cookies(public)
    (persona.path / "cookies.txt").write_text("")
    public.refresh_from_db()
    assert public.config["_PERSONA_COOKIES"] is True
    _, after_logout = capture_share(request, matches, "ArchiveBox")
    assert "1 logged-in snapshot" in after_logout and "www.loc.gov" in after_logout
    assert not approved_captures(matches, [[public.permissions, str(persona.pk), []]]).filter(pk=public.pk).exists()
    crawl.persona = Persona.objects.create(name="Research", created_by=admin_user)
    crawl.save()
    assert not approved_captures(matches, scope).exists()


def test_capture_share_anonymous_visibility(admin_user, admin_client):
    from archivebox.core.models import Snapshot
    from archivebox.core.share_review import approved_captures, capture_share
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona

    persona, _ = Persona.objects.get_or_create(name="Anonymous", defaults={"created_by": admin_user})
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, persona=persona)
    matches = Snapshot.objects.filter(crawl=crawl)
    public = Snapshot.objects.create(crawl=crawl, url="https://www.loc.gov/", config={"PERMISSIONS": "public"})
    request = admin_client.get("/admin/", **HOST).wsgi_request
    scope, html = capture_share(request, matches, "ArchiveBox")
    assert not html
    Snapshot.objects.create(crawl=crawl, url="https://catalog.loc.gov/", config={"PERMISSIONS": "unlisted"})
    assert list(approved_captures(matches, scope)) == [public]
    scope, html = capture_share(request, matches, "ArchiveBox")
    assert "Unlisted" in html and "credentials" not in html
    Snapshot.objects.create(crawl=crawl, url="https://www.nasa.gov/", config={"PERMISSIONS": "private"})
    assert approved_captures(matches, scope).count() == 2
    scope, html = capture_share(request, matches, "ArchiveBox")
    assert "logged-in" not in html
    assert "Private" in html and "Dangerous to share" in html and "data-anonymize" not in html
    from lxml.html import fromstring

    danger = fromstring(html).xpath('//*[contains(@class, "share-persona")][.//strong[@class="danger"]]')
    assert len(danger) == 1 and "www.nasa.gov" in danger[0].text_content() and "Safe to share" not in danger[0].text_content()
    for link in fromstring(html).xpath('//a[@class="share-snapshots"]'):
        records = admin_client.get(link.get("href"), **HOST).context["cl"].result_list
        assert len(records) == int(link.text.split()[0])
    assert approved_captures(matches, scope).count() == 3


@pytest.mark.parametrize("new_persona", [False, True])
def test_folder_confirmation_tracks_exposed_personas(admin_client, admin_user, new_persona):
    from django.test import Client
    from archivebox.core.models import Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.personas.models import Persona
    from archivebox.tests.conftest import WEB_TEST_HOST

    folder = Folder.objects.create(name="Research", permissions="private", created_by=admin_user)
    child = Folder.objects.create(name="Collections", parent=folder, permissions="private", created_by=admin_user)
    guest = user_manager().create_user(username="reader")
    viewer = Client(HTTP_HOST=WEB_TEST_HOST)
    viewer.force_login(guest)
    path = f"/admin/core/folder/{folder.pk}/set-permissions/"
    draft = {f"access_{guest.pk}": "read"}
    url = "https://www.loc.gov/"
    crawl = Crawl.objects.create(urls=url, created_by=admin_user, folder=child)
    set_persona_cookies(crawl, "www.loc.gov", "catalog.loc.gov")
    original = Snapshot.objects.create(crawl=crawl, folder=child, url=url, config={"PERMISSIONS": "private"})

    for fields in [draft, {"recipient": guest.pk, "access": "read"}, {**draft, "share_action": "confirmed"}]:
        assert "review" in admin_client.post(path, fields, **HOST).json()
        assert not folder.shared_with.exists()
    first = admin_client.post(path, {**draft, "share_action": "save"}, **HOST).json()
    confirmed = {**draft, "share_action": "confirmed", "confirmation": first["confirmation"]}
    other = user_manager().create_user(username="researcher")
    assert "review" in admin_client.post(path, {**confirmed, f"access_{other.pk}": "read"}, **HOST).json()
    assert not folder.shared_with.exists()

    # A crawl finishes between viewing the warning and pressing Share anyway.
    # Changing the number of captures alone must not reset the decision.
    if new_persona:
        persona = Persona.objects.create(name="Library", created_by=admin_user)
        crawl = Crawl.objects.create(urls=url, created_by=admin_user, folder=child, persona=persona)
        set_persona_cookies(crawl, "catalog.loc.gov")
    added = Snapshot.objects.create(crawl=crawl, folder=child, url="https://catalog.loc.gov/", config={"PERMISSIONS": "private"})
    response = admin_client.post(path, confirmed, **HOST).json()
    auth = "/admin/core/snapshot/auth/"
    if new_persona:
        assert "Library" in response["review"]
        assert not folder.shared_with.exists()
        for row in (original, added):
            assert viewer.get(auth, {"snapshot": row.pk}).status_code == 404
        confirmed["confirmation"] = response["confirmation"]
        response = admin_client.post(path, confirmed, **HOST).json()
    assert "review" not in response and list(folder.shared_with.all()) == [guest]
    for row in (original, added):
        assert viewer.get(auth, {"snapshot": row.pk}).status_code == 302
    admin_client.post(path, {f"access_{guest.pk}": "remove"}, **HOST)
    assert not folder.shared_with.exists()
    assert "review" in admin_client.post(path, confirmed, **HOST).json()
    assert not folder.shared_with.exists()
