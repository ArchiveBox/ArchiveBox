"""Exercise the real editor routes, native auth, persisted hooks and previews."""

import json

import pytest
from django.test import Client
from django.conf import settings

pytestmark = pytest.mark.django_db(transaction=True)
HOST = "admin.archivebox.localhost:5797"
BASE = "/admin/rules/"


def webhook_input(**overrides):
    return {
        "name": "Editor subscription",
        "ref": "archivebox.core.models.Snapshot",
        "signal": "BEFORE_CAPTURE",
        "enabled": False,
        "folder_id": None,
        "actions": [{"type": "add_tags", "add_tags": "Reviewed"}],
        "stop_processing": False,
        "stop_on_failure": True,
        **overrides,
    }


def post(client, path, value):
    return client.post(BASE + path, data=json.dumps(value), content_type="application/json", HTTP_HOST=HOST)


def test_editor_requires_superuser_and_csrf(admin_user, django_user_model):
    client = Client(enforce_csrf_checks=True)
    assert client.get(BASE, HTTP_HOST=HOST).status_code == 302
    assert client.get(BASE + "data/", HTTP_HOST=HOST).status_code == 302
    assert post(client, "save/", webhook_input()).status_code == 403
    password = "local-webhook-ui-test"
    admin_user.set_password(password)
    admin_user.save()
    login = client.get("/admin/login/", HTTP_HOST=HOST)
    assert login.status_code == 200
    response = client.post(
        "/admin/login/",
        {
            "username": admin_user.username,
            "password": password,
            "next": BASE,
            "csrfmiddlewaretoken": client.cookies[settings.CSRF_COOKIE_NAME].value,
        },
        HTTP_HOST=HOST,
    )
    assert response.status_code == 302
    assert client.get(BASE, HTTP_HOST=HOST).status_code == 200
    assert post(client, "save/", webhook_input()).status_code == 403
    response = client.post(
        BASE + "save/",
        data=json.dumps(webhook_input()),
        content_type="application/json",
        HTTP_HOST=HOST,
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 200, response.content
    from archivebox.api.models import Rule

    hook = Rule.objects.get(pk=response.json()["hook"]["id"])
    assert hook.created_by == admin_user and hook.actions == webhook_input()["actions"]
    ordinary = django_user_model.objects.create_user("webhook-staff", password=password, is_staff=True)
    client.logout()
    client.get("/admin/login/", HTTP_HOST=HOST)
    response = client.post(
        "/admin/login/",
        {
            "username": ordinary.username,
            "password": password,
            "next": BASE,
            "csrfmiddlewaretoken": client.cookies[settings.CSRF_COOKIE_NAME].value,
        },
        HTTP_HOST=HOST,
    )
    assert response.status_code == 302
    for path in (BASE, BASE + "data/"):
        assert client.get(path, HTTP_HOST=HOST).status_code == 403
    response = client.post(
        BASE + "save/",
        data=json.dumps(webhook_input()),
        content_type="application/json",
        HTTP_HOST=HOST,
        HTTP_X_CSRFTOKEN=client.cookies[settings.CSRF_COOKIE_NAME].value,
    )
    assert response.status_code == 403


def test_preview_uses_real_parent_folder_membership_without_running_actions(admin_client, admin_user, tmp_path):
    from archivebox.api.models import Rule
    from archivebox.core.models import Folder, Snapshot
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Process

    parent = Folder.objects.create(name="News", created_by=admin_user)
    child = Folder.objects.create(name="Hacker News", parent=parent, created_by=admin_user)
    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", created_by=admin_user)
    snapshot = Snapshot.objects.create(url="https://news.ycombinator.com/", title="Hacker News", crawl=crawl, folder=child)
    marker = tmp_path / "must-not-execute.txt"
    before_folders = list(Folder.objects.values("id", "name", "parent_id", "rules"))
    before_processes, before_hooks = Process.objects.count(), Rule.objects.count()
    response = post(
        admin_client,
        "preview/",
        webhook_input(
            signal="FOLDER_ENTERED",
            folder_id=str(parent.pk),
            actions=[
                {"type": "folder", "folder_id": str(parent.pk)},
                {"type": "python", "code": f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')"},
            ],
        ),
    )
    assert response.status_code == 200, response.content
    objects = response.json()["objects"]
    assert [item["id"] for item in objects] == [str(snapshot.pk)]
    assert objects[0]["payload"]["url"] == snapshot.url
    assert objects[0]["payload"]["folder_id"] == str(parent.pk)
    assert objects[0]["payload"]["event"] == "FOLDER_ENTERED"
    assert list(Folder.objects.values("id", "name", "parent_id", "rules")) == before_folders
    assert Process.objects.count() == before_processes and Rule.objects.count() == before_hooks
    assert not marker.exists()
    snapshot.refresh_from_db()
    assert snapshot.folder_id == child.pk


def test_editor_preserves_encrypted_legacy_authorization_without_exposing_it(admin_client, admin_user):
    from archivebox.api.models import Rule
    from django.db import connection

    token = "Bearer webhook-editor-regression"
    hook = Rule.objects.create(
        name="Legacy delivery",
        created_by=admin_user,
        ref="archivebox.core.models.Snapshot",
        signal="UPDATE",
        enabled=False,
        endpoint="https://example.com/events",
        auth_token=token,
    )
    response = admin_client.get(BASE + "data/", HTTP_HOST=HOST)
    item = next(item for item in response.json()["hooks"] if item["id"] == str(hook.pk))
    assert token not in response.content.decode() and item["has_auth_token"]
    assert "auth_token" not in item
    assert item["actions"] == [{"type": "http_request", "method": "POST", "endpoint": hook.endpoint, "headers": {}}]
    assert token not in admin_client.get(BASE, HTTP_HOST=HOST).content.decode()
    payload = webhook_input(id=str(hook.pk), name=hook.name, signal=hook.signal, actions=item["actions"], auth_token="")
    response = post(admin_client, "save/", payload)
    assert response.status_code == 200, response.content
    hook.refresh_from_db()
    assert hook.auth_token == token
    with connection.cursor() as cursor:
        cursor.execute("SELECT auth_token FROM api_outboundwebhook WHERE id = %s", [str(hook.pk)])
        assert token not in cursor.fetchone()[0]
    response = post(admin_client, "save/", {**payload, "clear_auth_token": "false"})
    assert response.status_code == 400, response.content
    hook.refresh_from_db()
    assert hook.auth_token == token
    response = post(admin_client, "save/", {**payload, "clear_auth_token": True})
    assert response.status_code == 200, response.content
    hook.refresh_from_db()
    assert hook.auth_token == ""


def test_editor_catalog_and_openapi_are_generated_from_installed_models(admin_client):
    from archivebox.api.webhook_events import event_catalog
    from archivebox.plugins.discovery import get_plugin_catalog

    response = admin_client.get(BASE + "data/", HTTP_HOST=HOST)
    assert response.status_code == 200
    data = response.json()
    assert data["models"] == event_catalog()
    assert data["plugins"] == sorted(get_plugin_catalog())
    assert all(model["emoji"] and model["events"] for model in data["models"])
    html = admin_client.get(BASE, HTTP_HOST=HOST).content.decode()
    assert "<h1>Rules</h1>" in html
    assert 'data-api-url="/api/v1/openapi.json"' in html
    assert "archivebox-webhook-mockup" not in html and "Interactive mockup" not in html
    response = admin_client.get("/api/v1/openapi.json", HTTP_HOST=HOST)
    assert response.status_code == 200
    schema = response.json()
    assert schema["openapi"] and schema["paths"]
    assert any("snapshot" in path and "get" in methods for path, methods in schema["paths"].items())


@pytest.mark.parametrize("body", ["{", "[]", "null", '{"actions": "not a list"}', '{"auth_token": {"invalid": "object"}}'])
def test_malformed_editor_input_never_persists(admin_client, body):
    from archivebox.api.models import Rule

    before = Rule.objects.count()
    for path in ("save/", "preview/"):
        response = admin_client.post(BASE + path, data=body, content_type="application/json", HTTP_HOST=HOST)
        assert response.status_code == 400, response.content
    assert Rule.objects.count() == before


def test_editor_saves_folder_and_relationship_scopes(admin_client):
    from archivebox.api.models import Rule
    from archivebox.core.models import Folder

    assert post(admin_client, "save/", webhook_input(signal="FOLDER_LEFT")).status_code == 400
    folder = post(admin_client, "save/", webhook_input(signal="FOLDER_LEFT", folder_id="*"))
    assert folder.status_code == 200, folder.content
    assert folder.json()["hook"]["folder_id"] == "*"
    rule_id = folder.json()["hook"]["id"]
    persisted = Rule.objects.get(pk=rule_id)
    assert persisted.folder_id is None and persisted.any_folder
    target = Folder.objects.create(name="Scoped folder")
    changed = post(admin_client, "save/", webhook_input(id=rule_id, signal="FOLDER_LEFT", folder_id=str(target.pk)))
    assert changed.status_code == 200, changed.content
    assert changed.json()["hook"]["folder_id"] == str(target.pk)
    persisted.refresh_from_db()
    assert persisted.folder_id == target.pk and not persisted.any_folder
    assert post(admin_client, "save/", webhook_input(folder_id="*")).status_code == 400

    catalog = admin_client.get(BASE + "data/", HTTP_HOST=HOST).json()["models"]
    snapshot = next(model for model in catalog if model["name"] == "Snapshot")
    assert {event["key"] for event in snapshot["events"] if event.get("relationship")} == {"M2M_ADD", "M2M_REMOVE", "M2M_CLEAR"}
    assert snapshot["relationships"] == [
        {"id": "shared_with", "name": "Shared with"},
        {"id": "shared_with_groups", "name": "Shared with groups"},
        {"id": "tags", "name": "Tags"},
    ]
    for scope in ("tags", "shared_with", "shared_with_groups", "*"):
        response = post(admin_client, "save/", webhook_input(name=f"Relationship {scope}", signal="M2M_ADD", relationship=scope))
        assert response.status_code == 200, response.content
        assert response.json()["hook"]["relationship"] == scope
    assert post(admin_client, "save/", webhook_input(signal="M2M_ADD", relationship="folder")).status_code == 400
    assert post(admin_client, "save/", webhook_input(relationship="tags")).status_code == 400


def test_rule_search_string_fields_and_plugin_scope(admin_client):
    from django.core.exceptions import ValidationError

    from archivebox.core.models import ArchiveResult, Snapshot
    from archivebox.core.smart_folders import RuleQuery
    from archivebox.crawls.models import Crawl
    from archivebox.machine.models import Machine, Process

    crawl = Crawl.objects.create(urls="https://news.ycombinator.com/", label="Daily News", tags_str="reading,read")
    snapshot = Snapshot.objects.create(url=crawl.urls, crawl=crawl, notes="Top stories")
    process = Process.objects.create(machine=Machine.current(), stderr="Saving to: index.html")
    ArchiveResult.objects.create(snapshot=snapshot, plugin="wget", status="succeeded", process=process, notes="Saved locally")
    ArchiveResult.objects.create(snapshot=snapshot, plugin="ytdlp", status="failed", notes="No videos")

    def preview(query):
        return post(
            admin_client,
            "preview/",
            webhook_input(signal="UPDATE", actions=[{"type": "search", "query": query}, {"type": "add_tags", "add_tags": "Read"}]),
        )

    for term in (
        'notes__iregex:"^top (stories|links)$"',
        'crawl__label__regex:"^Daily"',
        'tags__name__iregex:"^read"',
        'archiveresult__notes__iregex:"^saved"',
        "archiveresult__wget__output_size__lt:10MB",
        'archiveresult__wget__notes__iregex:"locally$"',
        'archiveresult__wget__succeeded__process__stderr__iregex:"^saving to:"',
    ):
        response = preview(term)
        assert response.status_code == 200, response.content
        assert [item["id"] for item in response.json()["objects"]] == [str(snapshot.pk)], term
    for term in (
        'notes__regex:"^top"',
        'archiveresult__wget__failed__notes__iregex:"saved"',
        'archiveresult__ytdlp__notes__iregex:"saved"',
    ):
        assert preview(term).json()["objects"] == []
    for term in ('notes__iregex:"["', "depth__iregex:0", "crawl__created_by__password__iregex:x", "archiveresult__wget__unknown__iregex:x"):
        assert preview(term).status_code == 400, term
    assert list(Snapshot.objects.filter(RuleQuery().compile({"query": "notes__iregex:stories"}))) == [snapshot]
    with pytest.raises(ValidationError):
        RuleQuery().compile({"query": "depth__iregex:0"})
