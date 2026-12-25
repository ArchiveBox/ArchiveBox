from archivebox.tests import user_manager
import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

from archivebox.core.models import Folder
from archivebox.tests.conftest import ADMIN_TEST_HOST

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
