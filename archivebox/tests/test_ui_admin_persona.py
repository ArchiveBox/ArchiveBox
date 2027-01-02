from archivebox.tests import require, profile_stats
from cProfile import Profile

import pytest

from django.urls import reverse

from archivebox.personas.importers import (
    discover_persona_template_profiles,
    import_persona_from_source,
    resolve_browser_profile_source,
    resolve_custom_import_source,
)
from archivebox.personas.models import Persona
from archivebox.tests.conftest import ADMIN_TEST_HOST


pytestmark = pytest.mark.django_db


def _make_profile_source(tmp_path):
    user_data_dir = tmp_path / "Chrome User Data"
    profile_dir = user_data_dir / "Default"
    profile_dir.mkdir(parents=True)
    (profile_dir / "Preferences").write_text("{}")
    return resolve_browser_profile_source(
        browser="chrome",
        user_data_dir=user_data_dir,
        profile_dir="Default",
        browser_binary="/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    )


def _make_persona_template_source(name="TemplatePersona"):
    from archivebox.config.constants import CONSTANTS

    user_data_dir = CONSTANTS.PERSONAS_DIR / name / "chrome_profile"
    profile_dir = user_data_dir / "Default"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "Preferences").write_text('{"profile":{"name":"Default"}}')
    (profile_dir / "Bookmarks").write_text('{"roots":{}}')
    (profile_dir / "Cache").mkdir(exist_ok=True)
    (profile_dir / "Cache" / "volatile").write_text("skip")
    return next(
        profile for profile in discover_persona_template_profiles(personas_dir=CONSTANTS.PERSONAS_DIR) if profile.source_name == name
    )


def test_resolve_custom_import_source_accepts_exact_profile_dir(tmp_path):
    user_data_dir = tmp_path / "Brave User Data"
    profile_dir = user_data_dir / "Profile 2"
    profile_dir.mkdir(parents=True)
    (profile_dir / "Preferences").write_text("{}")

    source = resolve_custom_import_source(str(profile_dir))

    assert source.kind == "browser-profile"
    assert source.user_data_dir == user_data_dir.resolve()
    assert source.profile_dir == "Profile 2"


def test_resolve_custom_import_source_accepts_cdp_url():
    source = resolve_custom_import_source("ws://127.0.0.1:9222/devtools/browser/test-session")

    assert source.kind == "cdp"
    assert source.cdp_url == "ws://127.0.0.1:9222/devtools/browser/test-session"


def test_discover_persona_template_profiles_finds_chrome_profile_dirs(tmp_path):
    personas_dir = tmp_path / "personas"
    chrome_profile = personas_dir / "ExistingPersona" / "chrome_profile"
    default_profile = chrome_profile / "Default"
    default_profile.mkdir(parents=True)
    (default_profile / "Preferences").write_text("{}")

    discovered = discover_persona_template_profiles(personas_dir=personas_dir)

    assert len(discovered) == 1
    assert discovered[0].browser == "persona"
    assert discovered[0].source_name == "ExistingPersona"
    assert discovered[0].profile_dir == "Default"
    assert discovered[0].user_data_dir == chrome_profile.resolve()


def test_discover_persona_template_profiles_finds_data_dir_personas():
    from archivebox.config.constants import CONSTANTS

    source = _make_persona_template_source("DataDirPersona")

    discovered = discover_persona_template_profiles()

    matching = [profile for profile in discovered if profile.source_name == "DataDirPersona"]
    assert len(matching) == 1
    assert matching[0].browser == "persona"
    assert matching[0].profile_dir == "Default"
    assert matching[0].user_data_dir == source.user_data_dir
    assert require(matching[0].user_data_dir).parent.parent == CONSTANTS.PERSONAS_DIR.resolve()


def test_persona_admin_add_view_skips_unreadable_chrome_profile_entries(admin_client):
    from archivebox.config.constants import CONSTANTS

    chrome_profile = CONSTANTS.PERSONAS_DIR / "UnreadableTemplatePersona" / "chrome_profile"
    default_profile = chrome_profile / "Default"
    default_profile.mkdir(parents=True, exist_ok=True)
    (default_profile / "Preferences").write_text('{"profile":{"name":"Default"}}')
    unreadable_dir = chrome_profile / "ActorSafetyLists"
    unreadable_dir.mkdir(parents=True, exist_ok=True)
    (unreadable_dir / "Preferences").write_text("{}")
    unreadable_dir.chmod(0)

    try:
        response = admin_client.get(reverse("admin:personas_persona_add"), HTTP_HOST=ADMIN_TEST_HOST)
    finally:
        unreadable_dir.chmod(0o700)

    assert response.status_code == 200
    assert b"UnreadableTemplatePersona" in response.content
    assert b"Persona Template" in response.content


def test_persona_admin_add_view_renders_import_ui(admin_client, admin_user, settings):
    from lxml import html

    source = _make_persona_template_source("RenderImportPersona")

    profile = Profile()
    response = profile.runcall(admin_client.get, reverse("admin:personas_persona_add"), HTTP_HOST=ADMIN_TEST_HOST)
    discovery_calls = sum(record[1] for (_, _, name), record in profile_stats(profile).items() if name == "discover_local_browser_profiles")

    assert response.status_code == 200
    assert discovery_calls == 1
    assert response.context["detected_profile_count"] == len(response.context["adminform"].form.discovered_profiles)
    assert require(source.source_name).encode() in response.content
    assert b"Persona Template" in response.content
    assert b"Auto-sync" in response.content
    assert b"<span data-mode-label>Blank Persona</span>" in response.content
    assert html.fromstring(response.content).xpath('//input[@name="import_mode" and @value="extension" and @checked]')
    assert b"Import via CDP (Advanced)" in response.content
    assert b"auth.json" in response.content
    assert b'<section id="plugin-settings" class="plugin-config-form" aria-label="Settings">' in response.content
    assert b'aria-label="Search plugin settings"' in response.content
    assert b'name="plugin_config__wget__WGET_TIMEOUT"' in response.content
    assert b'<div id="plugin-config" class="persona-plugin-config">' in response.content
    assert b'href="https://extension.archivebox.io/"' in response.content
    assert b"import cookies into this persona from another browser" in response.content
    assert "wide" in response.context["adminform"].fieldsets[0][1]["classes"]

    existing = Persona.objects.create(name="Existing Persona", created_by=admin_user)
    profile = Profile()
    change_url = reverse("admin:personas_persona_change", args=[existing.pk])
    changed = profile.runcall(admin_client.get, change_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert changed.status_code == 200
    assert not any(name == "discover_local_browser_profiles" for (_, _, name) in profile_stats(profile))
    assert require(source.source_name).encode() not in changed.content

    picker = admin_client.get(reverse("admin:personas_persona_browser_import", args=[existing.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert picker.status_code == 200
    assert b"Auto-sync" in picker.content
    assert html.fromstring(picker.content.decode()).xpath("//span[@data-mode-label]/text()") == [
        "⭐️ Sync via browser extension",
        "Browsers on your device",
        "Copy an existing Chrome profile",
        "Import via CDP (Advanced)",
    ]
    assert require(source.source_name).encode() in picker.content
    setup = admin_client.get(change_url, {"setup": "1"}, HTTP_HOST=ADMIN_TEST_HOST)
    assert b"<span data-mode-label>Blank Persona</span>" in setup.content
    assert b"Start with a blank Persona" in setup.content
    assert setup.content.index(b"Auto-sync") < setup.content.index(b'id="plugin-settings"')
    assert require(source.source_name).encode() in setup.content

    settings.CUSTOM_TEMPLATES_ENABLED = True
    custom = admin_client.get(change_url, HTTP_HOST=ADMIN_TEST_HOST)
    assert custom.status_code == 200
    assert source in custom.context["adminform"].form.discovered_profiles


def test_import_persona_from_source_copies_profile_without_browser_export(admin_user):
    from archivebox.personas.models import Persona

    source = _make_persona_template_source("ImporterTemplatePersona")
    persona = Persona.objects.create(name="AgentPersona", created_by=admin_user)

    result = import_persona_from_source(
        persona,
        source,
        copy_profile=True,
        import_cookies=False,
        capture_storage=False,
    )

    copied_profile = persona.path / "chrome_profile" / "Default"
    assert result.profile_copied is True
    assert result.cookies_imported is False
    assert result.storage_captured is False
    assert result.user_agent_imported is False
    assert (copied_profile / "Preferences").read_text() == '{"profile":{"name":"Default"}}'
    assert not (copied_profile / "Cache").exists()


def test_persona_admin_add_post_runs_shared_importer(admin_client, admin_user):
    from archivebox.personas.models import Persona

    source = _make_persona_template_source("AdminPostTemplatePersona")

    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "ImportedPersona",
            "created_by": str(admin_user.pk),
            "permissions": "public",
            "config": "{}",
            "import_mode": "discovered",
            "import_discovered_profile": source.choice_value,
            "import_copy_profile": "on",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    persona = Persona.objects.get(name="ImportedPersona")
    assert (persona.path / "chrome_profile" / "Default" / "Preferences").exists()
    assert not persona.COOKIES_FILE
    assert not persona.AUTH_STORAGE_FILE

    # Looking through the available sources should still allow unrelated changes.
    profile = persona.path / "chrome_profile" / "Default" / "Preferences"
    original = profile.read_bytes()
    for mode, permissions in (("discovered", "private"), ("custom", "public"), ("cdp", "private")):
        response = admin_client.post(
            reverse("admin:personas_persona_change", args=[persona.pk]),
            {
                "name": persona.name,
                "created_by": str(admin_user.pk),
                "permissions": permissions,
                "config": "{}",
                "import_mode": mode,
                "import_source": "",
                "import_extract_cookies": "on",
                "import_capture_storage": "on",
                "_save": "Save",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )
        assert response.status_code == 302
        persona.refresh_from_db()
        assert persona.config is not None
        assert persona.config["PERMISSIONS"] == permissions
        assert profile.read_bytes() == original


def test_persona_admin_extension_setup_after_save(admin_client, admin_user):
    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "Browser extension",
            "created_by": str(admin_user.pk),
            "permissions": "private",
            "import_mode": "extension",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    persona = Persona.objects.get(name="Browser extension")
    assert response["Location"] == reverse("admin:personas_persona_change", args=[persona.pk]) + "#persona-extension-setup"
    assert not persona.COOKIES_FILE and not persona.AUTH_STORAGE_FILE


def test_persona_admin_unset_cookie_paths_stay_unset(admin_client, admin_user):
    from html.parser import HTMLParser

    paths = {}

    class CookiePathInputs(HTMLParser):
        def handle_starttag(self, tag, attrs):
            field = dict(attrs)
            name = field.get("name", "")
            if (
                tag == "input"
                and require(name).startswith("plugin_config__")
                and require(name).endswith(("__COOKIES_FILE", "__AUTH_STORAGE_FILE"))
            ):
                paths[name] = field.get("value", "")

    url = reverse("admin:personas_persona_add")
    page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    CookiePathInputs().feed(page.content.decode())
    assert paths
    assert all(value == "" for value in paths.values())
    response = admin_client.post(
        url,
        {
            "name": "UnsetCookiePaths",
            "created_by": str(admin_user.pk),
            "permissions": "private",
            "config": "{}",
            "import_mode": "none",
            "_save": "Save",
            **paths,
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 302
    config = Persona.objects.get(name="UnsetCookiePaths").config
    assert config is not None
    assert "COOKIES_FILE" not in config
    assert "AUTH_STORAGE_FILE" not in config


def test_persona_admin_saves_typed_plugin_config(admin_client, admin_user):
    add_response = admin_client.get(reverse("admin:personas_persona_add"), HTTP_HOST=ADMIN_TEST_HOST)
    add_form = add_response.context["adminform"].form
    exposed_config_keys = {field["key"] for group in add_form.plugin_groups for card in group["plugins"] for field in card["config_fields"]}
    assert {key for key in exposed_config_keys if key.endswith("_BINARY")}
    assert "PLUGINS" not in exposed_config_keys
    assert b"Crawl plugins" not in add_response.content
    assert b'<option value="PLUGINS">' not in add_response.content
    assert (
        not {
            "ARCHIVE_DIR",
            "USERS_DIR",
            "PERSONAS_DIR",
            "CUSTOM_TEMPLATES_DIR",
        }
        & exposed_config_keys
    )

    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "PluginConfigPersona",
            "created_by": str(admin_user.pk),
            "permissions": "public",
            "config": "{}",
            "import_mode": "none",
            "plugin_config__wget__WGET_TIMEOUT": "77",
            "plugin_config__archivebox__PLUGINS": "pdf",
            "plugin_config__wget__WGET_WARC_ENABLED": "false",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )

    assert response.status_code == 302
    persona = Persona.objects.get(name="PluginConfigPersona")
    assert persona.config is not None
    assert persona.config["WGET_TIMEOUT"] == 77
    assert "PLUGINS" not in persona.config
    reopened = admin_client.get(reverse("admin:personas_persona_change", args=[persona.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert reopened.status_code == 200
    assert b"Crawl plugins" not in reopened.content
    assert b'name="plugin_config__wget__WGET_WARC_ENABLED"' in reopened.content

    # Existing selectors are still honored and must survive an unrelated admin save.
    persona.config["PLUGINS"] = "wget"
    persona.save(update_fields=["config"])
    updated = admin_client.post(
        reverse("admin:personas_persona_change", args=[persona.pk]),
        {
            "name": persona.name,
            "created_by": str(admin_user.pk),
            "permissions": "unlisted",
            "config": '{"PLUGINS": "pdf", "WGET_TIMEOUT": 77, "WGET_WARC_ENABLED": false}',
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert updated.status_code == 302
    persona.refresh_from_db()
    assert persona.config is not None
    assert persona.config["PLUGINS"] == "wget"
    assert persona.config["PERMISSIONS"] == "unlisted"
    assert persona.config["WGET_TIMEOUT"] == 77
    assert persona.config["WGET_WARC_ENABLED"] is False


def test_persona_config_save_heals_json_encoded_string_values(admin_user):
    persona = Persona.objects.create(
        name="QuotedConfigPersona",
        created_by=admin_user,
        config={
            "EXTRA_CONTEXT": 'prefix "inner" suffix',
            "USER_AGENT": '"ArchiveBox \\"Quoted\\" Agent"',
        },
    )

    persona.refresh_from_db()

    assert persona.config is not None
    assert persona.config["EXTRA_CONTEXT"] == 'prefix "inner" suffix'
    assert persona.config["USER_AGENT"] == 'ArchiveBox "Quoted" Agent'


def test_existing_persona_does_not_offer_bootstrap(admin_client, admin_user):
    persona = Persona.objects.create(name="Extension-synced", created_by=admin_user)
    response = admin_client.get(reverse("admin:personas_persona_change", args=[persona.pk]), HTTP_HOST=ADMIN_TEST_HOST)
    assert response.status_code == 200
    assert b'name="import_mode"' not in response.content
    assert b"Create a new Persona" not in response.content


@pytest.mark.django_db(transaction=True)
def test_persona_edit_reserves_sqlite_writer_before_reading(admin_client, admin_user):
    import json
    import sqlite3

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    credential = "synthetic-persona-test-value"
    persona = Persona.objects.create(name="WriterReservation", created_by=admin_user, config={"KAGI_SEARCH_API_KEY": credential})
    url = reverse("admin:personas_persona_change", args=[persona.pk])
    with CaptureQueriesContext(connection) as get_queries:
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
    assert page.status_code == 200
    assert credential.encode() not in page.content
    assert b'data-plugin-name="importer_search"' in page.content
    previous_mode = getattr(connection, "transaction_mode", None)
    if connection.vendor == "sqlite":
        assert all(query["sql"] != "BEGIN IMMEDIATE" for query in get_queries)
        with connection.cursor() as cursor:
            assert cursor.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    competing_writer_results = []

    def post(name):
        return admin_client.post(
            url,
            {
                "name": name,
                "created_by": str(admin_user.pk),
                "permissions": "public",
                "config": json.dumps({"KAGI_SEARCH_API_KEY": "", "USER_AGENT": "Persona writer test"}),
                "_save": "Save",
            },
            HTTP_HOST=ADMIN_TEST_HOST,
        )

    if connection.vendor == "sqlite":
        other = sqlite3.connect(connection.settings_dict["NAME"], timeout=0, isolation_level=None)

        def compete_after_persona_read(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if (
                not competing_writer_results
                and sql.lstrip().upper().startswith("SELECT")
                and "personas_persona" in sql
                and connection.in_atomic_block
            ):
                # Write a different row on a real WAL connection after this request
                # established its read snapshot, before Django's model UPDATE.
                try:
                    other.execute("UPDATE auth_user SET last_name='competing writer' WHERE id=?", (admin_user.pk,))
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    competing_writer_results.append("reserved")
                else:
                    competing_writer_results.append("committed")
            return result

        try:
            with connection.execute_wrapper(compete_after_persona_read), CaptureQueriesContext(connection) as queries:
                response = post(persona.name)
            assert competing_writer_results == ["reserved"]
            assert any(query["sql"] == "BEGIN IMMEDIATE" for query in queries)
            assert not any('FROM "machine_binary"' in query["sql"] for query in queries)
            assert getattr(connection, "transaction_mode") == previous_mode
            other.execute("UPDATE auth_user SET last_name='competing writer' WHERE id=?", (admin_user.pk,))
        finally:
            other.close()
    else:
        response = post(persona.name)

    assert response.status_code == 302
    persona.refresh_from_db()
    assert persona.config is not None
    assert persona.config["KAGI_SEARCH_API_KEY"] == credential
    assert persona.config["USER_AGENT"] == "Persona writer test"

    binary_link_reads = []

    def observe_render_sql(execute, sql, params, many, context):
        if 'FROM "machine_binary"' in sql:
            binary_link_reads.append(connection.in_atomic_block)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(observe_render_sql):
        invalid = post("")
    assert binary_link_reads and not any(binary_link_reads)
    assert invalid.status_code == 200
    assert "name" in invalid.context["adminform"].form.errors
    assert credential.encode() not in invalid.content
    assert b'data-plugin-name="importer_search"' in invalid.content
    assert getattr(connection, "transaction_mode", None) == previous_mode


def test_persona_rejects_schema_pattern_before_saving(admin_client, admin_user):
    response = admin_client.post(
        reverse("admin:personas_persona_add"),
        {
            "name": "InvalidResolution",
            "created_by": str(admin_user.pk),
            "permissions": "public",
            "config": "{}",
            "import_mode": "none",
            "plugin_config__screenshot__SCREENSHOT_RESOLUTION": "not a resolution",
            "_save": "Save",
        },
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert response.status_code == 200
    assert "SCREENSHOT_RESOLUTION" in str(response.context["adminform"].form.errors)
    assert not Persona.objects.filter(name="InvalidResolution").exists()
