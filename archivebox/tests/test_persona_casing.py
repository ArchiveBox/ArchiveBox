"""Persona names have the same identity on case-sensitive and insensitive disks."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from django.urls import reverse

from archivebox.personas.models import Persona
from archivebox.tests.conftest import ADMIN_TEST_HOST, api_client_request, get_free_port, run_archivebox_cmd, stop_server


def test_cli_create_reuses_case_insensitive_persona(initialized_archive):
    first = run_archivebox_cmd(["persona", "create", "--permissions=private", "personal"], cwd=initialized_archive, check=True)
    second = run_archivebox_cmd(["persona", "create", "--permissions=public", "PERSONAL"], cwd=initialized_archive, check=True)
    assert json.loads(second.stdout)["id"] == json.loads(first.stdout)["id"]
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        rows = db.execute("SELECT name, config FROM personas_persona WHERE name NOT IN ('Default', 'Anonymous')").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "personal"
    assert json.loads(rows[0][1])["PERMISSIONS"] == "private"
    assert len(json.loads(rows[0][1])["URL_DENYLIST"].splitlines()) == 16


@pytest.mark.django_db
def test_persona_exclusions_survive_rename_and_opt_out(admin_user):
    from archivebox.config.common import get_config
    from archivebox.config.url_presets import url_presets

    defaults = [f"preset:{key}" for key in url_presets()["defaultExclusions"]]
    assert len(defaults) == 16
    for name in ("Default", "Anonymous"):
        persona = Persona.objects.get(name=name)
        persona.name = f"{name} browsing"
        assert persona.config is not None
        persona.config["TIMEOUT"] = 74
        persona.save()
        persona.refresh_from_db()
        assert get_config(persona=persona).URL_DENYLIST.splitlines() == defaults
        for rules in ("\n".join(rule for rule in defaults if rule != "preset:gmail"), ""):
            assert persona.config is not None
            persona.config["URL_DENYLIST"] = rules
            persona.save()
            persona.refresh_from_db()
            assert get_config(persona=persona).URL_DENYLIST == rules
            assert persona.config is not None
            assert persona.config["TIMEOUT"] == 74

    custom = Persona.objects.create(name="Reading", config={"URL_DENYLIST": "mail.google.com"}, created_by=admin_user)
    assert get_config(persona=custom).URL_DENYLIST == "mail.google.com"


@pytest.mark.django_db
def test_add_form_reuses_existing_lowercase_default(admin_client, admin_user):
    Persona.objects.filter(name__in=["Default", "Anonymous"]).delete()
    original = Persona.objects.create(name="default", created_by=admin_user)
    response = admin_client.get("/add/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert list(Persona.objects.values_list("id", "name")) == [(original.id, "default")]


@pytest.mark.django_db
def test_add_form_does_not_create_personas(admin_client):
    Persona.objects.all().delete()
    assert not Persona.objects.exists()
    response = admin_client.get("/add/", HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert not Persona.objects.exists()


def test_init_creates_default_and_anonymous_personas(initialized_archive):
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        assert db.execute("SELECT name, permissions FROM personas_persona ORDER BY name").fetchall() == [
            ("Anonymous", "public"),
            ("Default", "public"),
        ]
        configs = {name: json.loads(value) for name, value in db.execute("SELECT name, config FROM personas_persona")}
        assert "URL_DENYLIST" not in configs["Default"]
        assert "URL_ALLOWLIST" not in configs["Anonymous"]
        assert configs["Anonymous"]["URL_DENYLIST"].splitlines() == [
            f"preset:{key}"
            for key in (
                "login",
                "passwords",
                "gmail",
                "email",
                "messages",
                "banking",
                "checkout",
                "nsfw",
                "accounts",
                "health",
                "personal",
                "payroll",
                "documents",
                "cloud",
                "calendar",
                "ai",
            )
        ]
    assert (initialized_archive / "personas" / "Default" / "chrome_profile").is_dir()


def test_anonymous_persona_is_seeded_once(initialized_archive):
    run_archivebox_cmd(["manage", "migrate", "personas", "0004"], cwd=initialized_archive, check=True)
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        db.execute("""UPDATE personas_persona SET name='anonymous', config='{"PERMISSIONS":"private","TIMEOUT":77}'
                      WHERE name='Anonymous'""")
        db.commit()
        original = db.execute("SELECT id, name, config FROM personas_persona ORDER BY name").fetchall()
        assert len(original) == 2
        run_archivebox_cmd(["init", "--quick"], cwd=initialized_archive, check=True)
        assert db.execute("SELECT id, name, config FROM personas_persona ORDER BY name").fetchall() == original


@pytest.mark.parametrize("spelling", ["Anonymous", "anonymous"])
def test_persona_fixtures_only_run_on_upgrade(initialized_archive, spelling):
    from archivebox.tests.conftest import cli_env, get_free_port, start_archivebox_server, stop_server

    # Older collections can have no Default and only the original public
    # Anonymous row. Upgrade them even when an unrelated profile exists.
    run_archivebox_cmd(["manage", "migrate", "personas", "0005"], cwd=initialized_archive, check=True)
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        db.execute("UPDATE personas_persona SET name='Research' WHERE name='Default'")
        db.execute("""UPDATE personas_persona SET name=?, config='{"PERMISSIONS":"public"}' WHERE name='Anonymous'""", (spelling,))
        db.commit()
    run_archivebox_cmd(["init", "--quick"], cwd=initialized_archive, check=True)
    with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
        configs = {name: json.loads(value) for name, value in db.execute("SELECT name, config FROM personas_persona")}
        assert set(configs) == {"Research", "Default", spelling}
        assert configs[spelling]["URL_DENYLIST"].startswith("preset:login\n")

    # Explicit deletions after that migration must survive both init and
    # server startup. Browser directories are independent of fixture rows.
    run_archivebox_cmd(
        ["manage", "shell", "--no-imports", "-c", "from archivebox.personas.models import Persona; Persona.objects.all().delete()"],
        cwd=initialized_archive,
        check=True,
    )
    run_archivebox_cmd(["init", "--quick"], cwd=initialized_archive, check=True)
    port = get_free_port()
    try:
        start_archivebox_server(initialized_archive, port=port, env=cli_env(port=port, server=True))
        with closing(sqlite3.connect(initialized_archive / "index.sqlite3")) as db:
            assert db.execute("SELECT name FROM personas_persona").fetchall() == []
    finally:
        stop_server(initialized_archive)


@pytest.mark.django_db(transaction=True)
def test_admin_delete_removes_files_before_recreating_with_different_case(admin_client, admin_user):
    from django.db import transaction

    Persona.objects.filter(name__in=["Default", "Anonymous"]).delete()
    persona = Persona.objects.create(name="personal", created_by=admin_user)
    persona.ensure_dirs()
    profile = persona.path / "chrome_profile" / "Preferences"
    profile.write_text('{"profile":{"name":"Private profile"}}')
    cookies = persona.path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    root = persona.path
    with transaction.atomic():
        Persona.objects.filter(pk=persona.pk).delete()
        assert profile.is_file() and cookies.is_file()
        transaction.set_rollback(True)
    assert profile.is_file() and cookies.is_file()
    response = admin_client.post(reverse("admin:personas_persona_delete", args=[persona.pk]), {"post": "yes"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 302
    assert not Persona.objects.filter(pk=persona.pk).exists()
    assert not root.exists()
    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "PERSONAL",
            "created_by": str(admin_user.pk),
            "permissions": "private",
            "config": "{}",
            "import_mode": "none",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302, response.content
    recreated = Persona.objects.get()
    assert recreated.name == "PERSONAL"
    assert recreated.config is not None
    assert len(recreated.config["URL_DENYLIST"].splitlines()) == 16
    assert (recreated.path / "chrome_profile").is_dir()
    assert not (recreated.path / "chrome_profile/Preferences").exists()
    assert not (recreated.path / "cookies.txt").exists()


@pytest.mark.django_db(transaction=True)
def test_extension_sync_reuses_persona_case(client, api_headers):
    Persona.objects.filter(name__in=["Default", "Anonymous"]).delete()
    original = Persona.objects.create(name="personal", config={"TIMEOUT": 37})
    response = api_client_request(
        client,
        "post",
        "/api/v1/personas/sync",
        payload={"extension_persona_id": "case-test", "name": "PERSONAL", "settings": {}},
        headers=api_headers,
    )
    assert response.status_code == 200, response.content
    assert response.json()["created"] is False
    assert response.json()["persona"]["id"] == str(original.pk)
    assert Persona.objects.count() == 1
    original.refresh_from_db()
    assert original.config is not None
    assert original.config["TIMEOUT"] == 37


@pytest.mark.django_db(transaction=True)
def test_admin_duplicate_name_identifies_existing_record_and_directory(admin_client, admin_user):
    # Transactional tests flush seeded rows between cases. Exercise the same
    # two profiles whether this case runs first on a worker or after a flush.
    Persona.objects.filter(name="Default").delete()
    anonymous = Persona.get_or_create_named("Anonymous", defaults={"config": {"PERMISSIONS": "public"}})
    original = Persona.objects.create(name="personal", created_by=admin_user)
    original.ensure_dirs()
    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "PERSONAL",
            "created_by": str(admin_user.pk),
            "permissions": "private",
            "config": "{}",
            "import_mode": "none",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert str(original.pk).encode() in response.content
    assert str(original.path).encode() in response.content
    assert set(Persona.objects.values_list("id", "name")) == {(anonymous.id, "Anonymous"), (original.id, "personal")}


@pytest.mark.django_db(transaction=True)
def test_admin_case_only_edit_preserves_profile_directory(admin_client, admin_user):
    persona = Persona.objects.create(name="personal", created_by=admin_user)
    persona.ensure_dirs()
    profile = persona.path / "chrome_profile" / "Preferences"
    profile.write_text('{"profile":{"name":"Keep this profile"}}')
    inode = profile.stat().st_ino
    response = admin_client.post(
        reverse("admin:personas_persona_change", args=[persona.pk]),
        {"name": "PERSONAL", "created_by": str(admin_user.pk), "permissions": "private", "config": "{}", "_save": "Save"},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302, response.content
    persona.refresh_from_db()
    assert persona.name == "personal"
    assert persona.config is not None
    assert len(persona.config["URL_DENYLIST"].splitlines()) == 16
    assert profile.stat().st_ino == inode
    assert profile.read_text() == '{"profile":{"name":"Keep this profile"}}'


@pytest.mark.django_db(transaction=True)
def test_extension_sync_rejects_legacy_case_conflicts_before_writing(client, api_headers):
    Persona.objects.filter(name__in=["Default", "Anonymous"]).delete()
    # Real rows representing collections created before case-insensitive matching.
    Persona.objects.bulk_create([Persona(name="personal"), Persona(name="PERSONAL")])
    response = api_client_request(
        client,
        "post",
        "/api/v1/personas/sync",
        payload={"extension_persona_id": "case-test-conflict", "name": "Personal", "settings": {}, "cookies_txt": "must not be written"},
        headers=api_headers,
    )
    assert response.status_code == 409, response.content
    assert "rename" in response.content.decode().lower()
    assert "manually" in response.content.decode().lower()
    assert Persona.objects.count() == 2
    assert all(str(persona.pk).encode() in response.content for persona in Persona.objects.all())
    assert all(not (persona.path / "cookies.txt").exists() for persona in Persona.objects.all())


@pytest.fixture
def case_sensitive_collection(tmp_path):
    """Exercise actual Linux-style directory collisions, including on macOS."""
    mount = tmp_path / "case-sensitive"
    mount.mkdir()
    if sys.platform == "darwin":
        image = tmp_path / "personas.sparseimage"
        subprocess.run(
            ["hdiutil", "create", "-size", "128m", "-type", "SPARSE", "-fs", "Case-sensitive APFS", "-volname", "PersonaTest", str(image)],
            check=True,
            capture_output=True,
        )
        subprocess.run(["hdiutil", "attach", "-nobrowse", "-mountpoint", str(mount), str(image)], check=True, capture_output=True)
    try:
        yield mount
    finally:
        if sys.platform == "darwin":
            subprocess.run(["hdiutil", "detach", str(mount)], check=True, capture_output=True)


def test_cli_rejects_case_conflicting_directories_without_mutating(case_sensitive_collection):
    collection = case_sensitive_collection
    run_archivebox_cmd(["init", "--quick"], cwd=collection, check=True)
    for name in ("Default", "default"):
        profile = collection / "personas" / name / "chrome_profile"
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "Preferences").write_text(name)
    commands = (["persona", "create", "Default"], ["init", "--quick"], ["server", "--daemonize", f"127.0.0.1:{get_free_port()}"])
    try:
        for command in commands:
            result = run_archivebox_cmd(command, cwd=collection)
            assert result.returncode != 0
            assert "rename" in result.stderr.lower()
            assert "manually" in result.stderr.lower()
            assert all(str(collection / "personas" / name) in result.stderr for name in ("Default", "default"))
    finally:
        stop_server(collection)
    with closing(sqlite3.connect(collection / "index.sqlite3")) as db:
        assert db.execute("SELECT name FROM personas_persona ORDER BY name").fetchall() == [("Anonymous",), ("Default",)]
    for name in ("Default", "default"):
        assert (collection / "personas" / name / "chrome_profile" / "Preferences").read_text() == name


def test_cli_adopts_existing_directory_spelling_on_case_sensitive_disk(case_sensitive_collection):
    collection = case_sensitive_collection
    run_archivebox_cmd(["init", "--quick"], cwd=collection, check=True)
    profile = collection / "personas" / "personal" / "chrome_profile" / "Preferences"
    profile.parent.mkdir(parents=True)
    profile.write_text('{"profile":{"name":"Keep me"}}')
    inode = profile.stat().st_ino
    run_archivebox_cmd(["persona", "create", "PERSONAL"], cwd=collection, check=True)
    with closing(sqlite3.connect(collection / "index.sqlite3")) as db:
        assert db.execute("SELECT name FROM personas_persona ORDER BY name").fetchall() == [("Anonymous",), ("Default",), ("personal",)]
        # A legacy database can disagree with an existing directory's spelling.
        db.execute("UPDATE personas_persona SET name='PERSONAL' WHERE name='personal'")
        db.commit()
    result = run_archivebox_cmd(["persona", "create", "Personal"], cwd=collection, check=True)
    assert json.loads(result.stdout)["name"] == "personal"
    assert not (collection / "personas" / "PERSONAL").exists()
    assert profile.stat().st_ino == inode
    assert profile.read_text() == '{"profile":{"name":"Keep me"}}'
