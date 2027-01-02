"""First non-staff access to a Persona's logged-in captures."""

import pytest
from django.urls import reverse
from django.utils import timezone

from archivebox.core.models import Folder, Snapshot
from archivebox.crawls.models import Crawl
from archivebox.personas.models import Persona
from archivebox.tests import user_manager
from archivebox.tests.conftest import ADMIN_TEST_HOST, set_persona_cookies

pytestmark = pytest.mark.django_db(transaction=True)
HOST = {"HTTP_HOST": ADMIN_TEST_HOST}


@pytest.mark.parametrize("nested", [False, True])
def test_first_nonstaff_share_marks_persona(admin_user, admin_client, nested):
    staff = user_manager().create_user(username="editor", is_staff=True)
    guest = user_manager().create_user(username="reader")
    parent = Folder.objects.create(name="Library", created_by=admin_user, permissions="private")
    folder = Folder.objects.create(name="Research", parent=parent, created_by=admin_user, permissions="private")
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, folder=folder)
    set_persona_cookies(crawl, "www.loc.gov", "catalog.loc.gov", "www.nasa.gov", "science.nasa.gov")
    original = crawl.persona
    row = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS": "private"})
    target = parent if nested else row
    path = reverse(f"admin:core_{target._meta.model_name}_set_permissions", args=[target.pk])
    edit = reverse("admin:personas_persona_change", args=[original.pk])

    def share(user, access):
        draft = {"share_action": "save", f"access_{user.pk}": access}
        data = admin_client.post(path, draft, **HOST).json()
        if "review" in data:
            assert "Dangerous to share" in data["review"]
            target.refresh_from_db()
            if access == "read":
                assert not target.shared_with.filter(pk=user.pk).exists()
            data = admin_client.post(path, {**draft, "share_action": "confirmed", "confirmation": data["confirmation"]}, **HOST).json()
        assert "review" not in data
        assert target.shared_with.filter(pk=user.pk).exists() == (access == "read")

    share(staff, "read")
    persona = Persona.objects.get(pk=original.pk)
    assert persona.burned_at is None
    assert b'id="persona-burned"' not in admin_client.get(edit, **HOST).content
    start = timezone.now()
    share(guest, "read")
    first = Persona.objects.get(pk=original.pk).burned_at
    assert first and start <= first <= timezone.now()
    share(guest, "remove")
    share(guest, "read")
    # A stale form loaded before the first share must not clear the warning.
    original.save()
    persona.refresh_from_db()
    assert persona.burned_at == first
    page = admin_client.get(edit, **HOST)
    assert page.status_code == 200
    assert b'id="persona-burned"' in page.content
    assert timezone.localtime(first).strftime("%Y-%m-%d %H:%M:%S").encode() in page.content
    assert page.context["burned_domains"] == ["catalog.loc.gov", "science.nasa.gov", "www.loc.gov"]
    assert ", ".join(page.context["burned_domains"]).encode() in page.content
    assert b"1 other" in page.content


@pytest.mark.parametrize("operation", ["move", "capture", "reparent"])
def test_logged_in_capture_enters_shared_folder(admin_user, admin_client, operation):
    from archivebox.core.permissions import can_read_private_snapshot
    from archivebox.core.share_review import record_persona_cookies

    guest = user_manager().create_user(username="reader")
    parent = Folder.objects.create(name="Library", created_by=admin_user, permissions="private")
    folder = Folder.objects.create(
        name="Research",
        parent=None if operation == "reparent" else parent,
        created_by=admin_user,
        permissions="private",
    )
    path = reverse("admin:core_folder_set_permissions", args=[parent.pk])
    response = admin_client.post(path, {"share_action": "save", f"access_{guest.pk}": "read"}, **HOST)
    assert response.status_code == 200 and parent.shared_with.filter(pk=guest.pk).exists()
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user)
    set_persona_cookies(crawl, "www.loc.gov")
    row = Snapshot.objects.create(
        crawl=crawl,
        folder=None if operation == "move" else folder,
        url=crawl.urls,
        config={"PERMISSIONS": "private"},
    )
    record_persona_cookies(row)
    set_persona_cookies(crawl)
    if operation != "capture":
        assert Persona.objects.get(pk=crawl.persona_id).burned_at is None
        assert not can_read_private_snapshot(guest, row)
        if operation == "move":
            response = admin_client.post(
                "/admin/core/snapshot/",
                {"action": "move_to_folder", "folder_destination": folder.pk, "_selected_action": str(row.pk)},
                **HOST,
            )
            assert response.status_code == 302
            row.refresh_from_db()
        else:
            folder.parent = parent
            folder.save(update_fields=["parent"])
    assert can_read_private_snapshot(guest, row)
    assert Persona.objects.get(pk=crawl.persona_id).burned_at is not None


def test_anonymous_and_unrelated_cookies_stay_unmarked(admin_user, admin_client):
    guest = user_manager().create_user(username="reader")
    for name in ("Anonymous", "Research"):
        persona = Persona.get_or_create_named(name, defaults={"created_by": admin_user})
        crawl = Crawl.objects.create(urls="https://science.nasa.gov/", created_by=admin_user, persona=persona)
        if name != "Anonymous":
            set_persona_cookies(crawl, "www.nasa.gov")
        row = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS": "private"})
        path = reverse("admin:core_snapshot_set_permissions", args=[row.pk])
        response = admin_client.post(path, {"share_action": "save", f"access_{guest.pk}": "read"}, **HOST)
        assert response.status_code == 200 and row.shared_with.filter(pk=guest.pk).exists()
        persona.refresh_from_db()
        assert persona.burned_at is None


@pytest.mark.parametrize("visibility", ["unlisted", "public"])
@pytest.mark.parametrize("when", ["capture", "snapshot", "crawl", "edit"])
def test_published_capture_marks_persona(admin_user, admin_client, visibility, when):
    from archivebox.core.share_review import record_persona_cookies

    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user, config={"PERMISSIONS": "private"})
    set_persona_cookies(crawl, "www.loc.gov")
    row = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS": visibility if when == "capture" else "private"})
    record_persona_cookies(row)
    set_persona_cookies(crawl)
    if when == "edit":
        row.config["PERMISSIONS"] = visibility
        row.save(update_fields=["config"])
    elif when != "capture":
        target = row if when == "snapshot" else crawl
        path = reverse(f"admin:{target._meta.app_label}_{target._meta.model_name}_set_permissions", args=[target.pk])
        draft = {"share_action": "save", "permissions": visibility}
        review = admin_client.post(path, draft, **HOST).json()
        assert "Dangerous to share" in review["review"]
        assert Persona.objects.get(pk=crawl.persona_id).burned_at is None
        response = admin_client.post(path, {**draft, "share_action": "confirmed", "confirmation": review["confirmation"]}, **HOST)
        assert response.status_code == 200
    row.refresh_from_db()
    assert row.permissions == visibility
    first = Persona.objects.get(pk=crawl.persona_id).burned_at
    assert first
    Snapshot.objects.filter(pk=row.pk).update_snapshot_permissions("private")
    Snapshot.objects.filter(pk=row.pk).update_snapshot_permissions("public")
    assert Persona.objects.get(pk=crawl.persona_id).burned_at == first


def test_burned_domains_preview_is_bounded_and_deduplicated(admin_user, admin_client):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from archivebox.core.share_review import record_persona_cookies

    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user)
    hosts = ["www.loc.gov", "catalog.loc.gov", "www.nasa.gov", "science.nasa.gov", "www.noaa.gov"]
    set_persona_cookies(crawl, *hosts)
    for host in [*hosts, "www.nasa.gov:8443"]:
        row = Snapshot.objects.create(crawl=crawl, url=f"https://{host}/", config={"PERMISSIONS": "private"})
        record_persona_cookies(row)
    shared = Snapshot.objects.get(crawl=crawl, url="https://www.nasa.gov:8443/")
    shared.shared_with.add(user_manager().create_user(username="reader"))
    set_persona_cookies(crawl, "www.nasa.gov", "www.usgs.gov")
    with CaptureQueriesContext(connection) as queries:
        page = admin_client.get(reverse("admin:personas_persona_change", args=[crawl.persona_id]), **HOST)
    assert page.status_code == 200
    assert len(set(page.context["burned_domains"])) == 3
    assert page.context["burned_remaining"] == 3
    recorded = [q["sql"].upper() for q in queries if "_PERSONA_COOKIES" in q["sql"]]
    assert any("COUNT(" in sql for sql in recorded)
    assert all("LIMIT 3" in sql or "COUNT(" in sql for sql in recorded)


@pytest.mark.parametrize("operation", ["create", "collect", "retry"])
def test_existing_cookies_in_shared_folder(admin_user, operation):
    from archivebox.core.share_review import record_persona_cookies

    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user)
    set_persona_cookies(crawl, "www.loc.gov")
    parent = Folder.objects.create(name="Library", created_by=admin_user)
    items = Folder.objects.create(name="Items", created_by=admin_user, parent=parent)
    guest = user_manager().create_user(username="reader")
    items.shared_with.add(guest)
    if operation == "create":
        Snapshot.objects.create(crawl=crawl, url=crawl.urls, folder=items, config={"PERMISSIONS": "private", "_PERSONA_COOKIES": True})
    else:
        row = Snapshot.objects.create(crawl=crawl, url=crawl.urls, config={"PERMISSIONS": "private"})
        record_persona_cookies(row)
        set_persona_cookies(crawl)
        assert Persona.objects.get(pk=crawl.persona_id).burned_at is None
        # Historical rows may predate normalization of a folder into Items.
        Snapshot.objects.filter(pk=row.pk).update(folder=parent if operation == "collect" else items)
        if operation == "collect":
            parent.collect_children()
        else:
            row.refresh_from_db()
            record_persona_cookies(row)
        row.refresh_from_db()
        assert row.folder_id == items.pk
    assert Persona.objects.get(pk=crawl.persona_id).burned_at is not None


def test_renaming_shared_folder_does_not_rescan_children(admin_user):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    parent = Folder.objects.create(name="Library", created_by=admin_user)
    parent.shared_with.add(user_manager().create_user(username="reader"))
    child = Folder.objects.create(name="Research", created_by=admin_user, parent=parent)
    child.name = "Science"
    with CaptureQueriesContext(connection) as queries:
        child.save()
    assert not any("_PERSONA_COOKIES" in query["sql"] for query in queries)
