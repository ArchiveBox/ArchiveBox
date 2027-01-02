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
    assert b"catalog.loc.gov" in page.content and b"1 other" in page.content


@pytest.mark.parametrize("operation", ["move", "capture", "reparent"])
def test_logged_in_capture_enters_shared_folder(admin_user, admin_client, operation):
    from archivebox.core.permissions import can_read_private_snapshot
    from archivebox.core.share_review import record_persona_cookies

    guest = user_manager().create_user(username="reader")
    parent = Folder.objects.create(name="Library", created_by=admin_user, permissions="private")
    folder = Folder.objects.create(
        name="Research", parent=None if operation == "reparent" else parent, created_by=admin_user, permissions="private"
    )
    path = reverse("admin:core_folder_set_permissions", args=[parent.pk])
    response = admin_client.post(path, {"share_action": "save", f"access_{guest.pk}": "read"}, **HOST)
    assert response.status_code == 200 and parent.shared_with.filter(pk=guest.pk).exists()
    crawl = Crawl.objects.create(urls="https://www.loc.gov/", created_by=admin_user)
    set_persona_cookies(crawl, "www.loc.gov")
    row = Snapshot.objects.create(
        crawl=crawl, folder=None if operation == "move" else folder, url=crawl.urls, config={"PERMISSIONS": "private"}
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
